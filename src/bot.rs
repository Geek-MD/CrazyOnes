use crate::{db, monitor, resources, Config};
use anyhow::{bail, Context, Result};
use include_dir::{include_dir, Dir};
use reqwest::blocking::Client;
use rusqlite::{params, Connection, OptionalExtension, TransactionBehavior};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Mutex, OnceLock,
};
use std::time::{Duration, Instant};

static TRANSLATIONS: Dir<'_> = include_dir!("$CARGO_MANIFEST_DIR/translations");
type Labels = HashMap<String, String>;
static TEXT: OnceLock<Mutex<HashMap<String, Labels>>> = OnceLock::new();
static LANGUAGES: OnceLock<Labels> = OnceLock::new();
const PUBLIC: &[&str] = &[
    "start", "stop", "updates", "language", "about", "help", "version",
];
const ADMIN: &[&str] = &["rebuild", "stat", "subscribers", "hash", "force"];

fn translation(locale: &str, key: &str) -> String {
    let base = locale.split('-').next().unwrap_or_default();
    let fallback = if base == "es" { "es-es" } else { "strings" };
    let cache = TEXT.get_or_init(|| Mutex::new(HashMap::new()));
    let Ok(mut cache) = cache.lock() else {
        return key.to_owned();
    };
    // Telegram locale and subscribed catalog codes are labels, not filesystem paths.
    for code in [locale, fallback, "strings"] {
        if code.len() > 16 || !code.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
            continue;
        }
        let labels = cache.entry(code.to_owned()).or_insert_with(|| {
            TRANSLATIONS
                .get_file(format!("{code}.json"))
                .and_then(|f| serde_json::from_slice(f.contents()).ok())
                .unwrap_or_default()
        });
        if let Some(value) = labels.get(key) {
            return value.clone();
        }
    }
    key.to_owned()
}

fn tr(locale: &str, key: &str, args: &[(&str, &str)]) -> String {
    let mut value = translation(locale, key);
    for (field, replacement) in args {
        value = value.replace(&format!("{{{field}}}"), replacement);
    }
    value
}

fn language_name(locale: &str) -> &str {
    LANGUAGES
        .get_or_init(|| {
            serde_json::from_str(include_str!("../assets/languages.json"))
                .expect("valid language name catalog")
        })
        .get(locale)
        .map(String::as_str)
        .unwrap_or(locale)
}

struct Api {
    client: Client,
    base: String,
}
impl Api {
    fn new(token: &str) -> Result<Self> {
        if !token
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b':' | b'_' | b'-'))
        {
            bail!("invalid Telegram token format");
        }
        Ok(Self {
            client: monitor::client()?,
            base: format!("https://api.telegram.org/bot{token}/"),
        })
    }

    fn call(&self, method: &str, params: &Value) -> Result<Value> {
        let response = self
            .client
            .post(format!("{}{method}", self.base))
            .json(params)
            .send()
            .map_err(|error| error.without_url())?;
        let status = response.status();
        let mut result: Value = response.json().map_err(|error| error.without_url())?;
        if !status.is_success() || result["ok"] != true {
            let detail = result["description"].as_str().unwrap_or("invalid response");
            bail!("Telegram {method} returned {status}: {detail}");
        }
        Ok(result["result"].take())
    }

    fn send(&self, chat: i64, message: &str) -> Result<()> {
        for part in chunks(message) {
            self.call(
                "sendMessage",
                &json!({"chat_id":chat,"text":part,"link_preview_options":{"is_disabled":true}}),
            )?;
        }
        Ok(())
    }
}

fn chunks(message: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut rest = message;
    while !rest.trim().is_empty() {
        let mut boundary = rest.len();
        let mut used = 0;
        for (offset, ch) in rest.char_indices() {
            used += ch.len_utf16();
            if used > 4000 {
                boundary = offset;
                break;
            }
        }
        if boundary < rest.len() {
            if let Some(line) = rest[..boundary].rfind('\n').filter(|p| *p > 0) {
                boundary = line + 1;
            }
        }
        let (part, tail) = rest.split_at(boundary);
        if !part.trim().is_empty() {
            parts.push(part);
        }
        rest = tail;
    }
    parts
}

fn release_text(header: &str, releases: &[db::Release]) -> String {
    let mut lines = vec![header.trim_end().to_owned()];
    for (index, release) in releases.iter().enumerate() {
        lines.push(format!(
            "{}. {} · {}\n{}",
            index + 1,
            release.name,
            release.date,
            release.target
        ));
        if let Some(url) = &release.url {
            lines.push(url.clone());
        }
    }
    lines.join("\n\n")
}

fn last_signature(sub: &db::Subscription, confirmed: bool) -> Option<&str> {
    let marker = confirmed
        .then(|| sub.payload["last_notified_update_signature"].as_str())
        .flatten();
    marker
        .or_else(|| sub.payload["last_update_signature"].as_str())
        .filter(|value| !value.is_empty())
}

fn previously_delivered(
    conn: &Connection,
    sub: &db::Subscription,
    known: &mut BTreeSet<String>,
) -> Result<()> {
    if let Some(items) = sub.payload["notified_update_blocks"].as_array() {
        for item in items {
            if item["language_code"].as_str() == Some(sub.locale()) {
                if let Some(hash) = item["hash"].as_str() {
                    known.extend(db::block_identities(conn, sub.locale(), hash)?);
                }
            }
        }
    }
    Ok(())
}

fn candidates(
    conn: &Connection,
    sub: &db::Subscription,
    current: &[db::Release],
    pending: Option<&PendingReleases>,
    forced: bool,
) -> Result<Vec<db::Release>> {
    let marker = last_signature(sub, forced);
    let marker_identity = marker.and_then(db::signature_identity);
    let boundary = marker_identity
        .as_ref()
        .and_then(|id| current.iter().position(|item| item.identity() == *id))
        .or_else(|| {
            if marker.is_some() {
                return None;
            }
            let legacy_id = sub.payload["last_update_id"].as_i64()?;
            current.iter().position(|item| item.id == legacy_id)
        });
    let marker_date = marker.and_then(|sig| sig.split('|').nth(2));
    let mut candidates = Vec::new();
    if let Some(pending) = pending.filter(|work| !work.identities.is_empty()) {
        let prior = sub.payload["last_update_block_hash"]
            .as_str()
            .map(|hash| db::block_identities(conn, sub.locale(), hash))
            .transpose()?;
        let has_baseline = prior.as_ref().is_some_and(|values| !values.is_empty());
        let mut known = prior.unwrap_or_default();
        previously_delivered(conn, sub, &mut known)?;
        for (position, item) in current.iter().enumerate() {
            let beyond_marker = boundary.map_or_else(
                || marker_date.is_some_and(|date| item.date.as_str() > date),
                |value| position < value,
            );
            if !has_baseline && !beyond_marker {
                continue;
            }
            let key = item.identity();
            if (pending.identities.contains(&key) || (pending.legacy && beyond_marker))
                && known.insert(key)
            {
                candidates.push(item.clone());
            }
        }
    } else if let Some(boundary) = boundary {
        if forced {
            let mut known = BTreeSet::new();
            previously_delivered(conn, sub, &mut known)?;
            candidates.extend(
                current[..boundary]
                    .iter()
                    .filter(|item| known.insert(item.identity()))
                    .cloned(),
            );
        } else {
            candidates.extend_from_slice(&current[..boundary]);
        }
    } else if forced {
        candidates.extend(current.iter().take(10).cloned());
    } else if let Some(date) = marker_date {
        candidates.extend(
            current
                .iter()
                .filter(|release| release.date.as_str() > date)
                .cloned(),
        );
    }
    candidates.sort_by(|left, right| right.date.cmp(&left.date));
    Ok(candidates)
}

struct Delivery {
    ids: Vec<i64>,
    catalog: BTreeMap<String, Vec<db::Release>>,
    identities: BTreeMap<String, PendingReleases>,
}

#[derive(Default)]
struct PendingReleases {
    identities: BTreeSet<String>,
    legacy: bool,
}

fn claim_batch(conn: &mut Connection) -> Result<Delivery> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let jobs = {
        let mut stmt=tx.prepare("SELECT id,payload_json FROM jobs WHERE job_type='updates' AND status='pending' ORDER BY id")?;
        let rows = stmt.query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let mut delivery = Delivery {
        ids: Vec::new(),
        catalog: BTreeMap::new(),
        identities: BTreeMap::new(),
    };
    for (id, payload) in jobs {
        let payload: Value = serde_json::from_str(&payload)?;
        let identities = payload["release_identities"].as_array().map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_owned)
                .collect::<BTreeSet<_>>()
        });
        for locale in payload["updated_languages"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            let pending = delivery.identities.entry(locale.to_owned()).or_default();
            if let Some(new) = &identities {
                pending.identities.extend(new.iter().cloned());
            } else {
                pending.legacy = true;
            }
        }
        tx.execute("UPDATE jobs SET status='processing' WHERE id=?1", [id])?;
        delivery.ids.push(id);
    }
    for locale in delivery.identities.keys() {
        if tx
            .query_row(
                "SELECT 1 FROM subscriptions WHERE active=1 AND language_code=?1 LIMIT 1",
                [locale],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .is_some()
        {
            delivery
                .catalog
                .insert(locale.to_owned(), db::releases(&tx, locale)?);
        }
    }
    tx.commit()?;
    Ok(delivery)
}

#[derive(Default)]
struct Counts {
    sent: usize,
    unchanged: usize,
    skipped: usize,
    failed: usize,
}

fn deliver(conn: &mut Connection, api: &Api, batch: &Delivery, force: bool) -> Result<Counts> {
    let mut counts = Counts::default();
    for mut sub in db::subscriptions(conn)? {
        let Some(current) = batch.catalog.get(sub.locale()).filter(|p| !p.is_empty()) else {
            counts.skipped += 1;
            continue;
        };
        let pending = batch.identities.get(sub.locale());
        let work = (|| {
            let new = candidates(conn, &sub, current, pending, force)?;
            if !new.is_empty() {
                api.send(
                    sub.chat,
                    &release_text(&tr(sub.locale(), "new_updates_header", &[]), &new),
                )?;
            }
            if !new.is_empty()
                || sub.payload["last_update_signature"].as_str() != Some(&current[0].signature())
            {
                db::remember_delivery(conn, &mut sub, current, &new)?;
            }
            Ok::<_, anyhow::Error>(!new.is_empty())
        })();
        match work {
            Ok(true) => counts.sent += 1,
            Ok(false) => counts.unchanged += 1,
            Err(error) => {
                counts.failed += 1;
                log::warn!("delivery failed for chat {}: {error}", sub.chat);
            }
        }
    }
    Ok(counts)
}

fn queued(conn: &mut Connection, api: &Api, sampler: &resources::Sampler) -> Result<()> {
    let batch = claim_batch(conn)?;
    if batch.ids.is_empty() {
        return Ok(());
    }
    let result = {
        let _phase = sampler.phase("sending");
        deliver(conn, api, &batch, false)
    };
    let complete = result.as_ref().is_ok_and(|report| report.failed == 0);
    let tx = conn.transaction()?;
    for id in batch.ids {
        if complete {
            tx.execute("DELETE FROM jobs WHERE id=?1", [id])?;
        } else {
            tx.execute("UPDATE jobs SET status='pending' WHERE id=?1", [id])?;
        }
    }
    tx.commit()?;
    result.map(|_| ())
}

fn error_alerts(conn: &mut Connection, api: &Api, admin: i64) -> Result<()> {
    let errors = {
        let mut stmt=conn.prepare("SELECT id,source,message,context_json FROM scraping_errors WHERE notified_at IS NULL ORDER BY id LIMIT 10")?;
        let rows = stmt.query_map([], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    if errors.is_empty() {
        return Ok(());
    }
    let mut lines = vec!["🚨 CrazyOnes scraping error".to_owned()];
    for (_, source, message, context) in &errors {
        lines.push(format!(
            "{source}: {}\n{}",
            message.chars().take(220).collect::<String>(),
            context.chars().take(180).collect::<String>()
        ));
    }
    api.send(admin, &lines.join("\n\n"))?;
    let tx = conn.transaction()?;
    for (id, ..) in errors {
        tx.execute(
            "UPDATE scraping_errors SET notified_at=?1 WHERE id=?2",
            params![db::now(), id],
        )?;
    }
    tx.commit()?;
    Ok(())
}

fn subscriber(chat: &Value, existing: Option<db::Subscription>, chat_id: i64) -> db::Subscription {
    let mut sub = existing.unwrap_or_else(|| db::Subscription {
        chat: chat_id,
        payload: json!({"language_code":"en-us","active":false,"subscribed_at":db::now()}),
    });
    sub.payload["chat_type"] = chat["type"].clone();
    for (target, field) in [
        ("chat_username", "username"),
        ("chat_name", "title"),
        ("chat_name", "first_name"),
    ] {
        if let Some(value) = chat[field].as_str() {
            sub.payload[target] = json!(value);
        }
    }
    sub
}

fn recent(conn: &Connection, api: &Api, chat: i64, locale: &str, tag: &str) -> Result<()> {
    let all = db::releases(conn, locale)?;
    let tag = tag.to_lowercase();
    let selected: Vec<_> = all
        .into_iter()
        .filter(|r| {
            tag.is_empty()
                || r.name
                    .to_lowercase()
                    .split(|ch: char| !ch.is_alphanumeric())
                    .any(|part| part == tag)
        })
        .take(10)
        .collect();
    if selected.is_empty() {
        return if tag.is_empty() {
            api.send(chat, &tr(locale, "updates_no_updates", &[]))
        } else {
            api.send(
                chat,
                &tr(locale, "updates_not_found_no_suggestions", &[("tag", &tag)]),
            )
        };
    }
    api.send(
        chat,
        &release_text(
            &tr(
                locale,
                "recent_updates_header",
                &[("count", &selected.len().to_string())],
            ),
            &selected,
        ),
    )
}

fn locale_status(conn: &Connection, locale: &str, code: Option<&str>) -> Result<String> {
    let all = db::statuses(conn)?;
    let mut report = vec![tr(locale, "scrape_status_title", &[])];
    let failed = all.iter().filter(|status| status.failures > 0).count();
    if code.is_none() {
        report.push(tr(
            locale,
            "scrape_status_summary",
            &[
                ("total", &all.len().to_string()),
                ("failures", &failed.to_string()),
            ],
        ));
    }
    let visible: Vec<_> = all
        .iter()
        .filter(|s| code.map_or(s.failures > 0, |c| c == s.locale))
        .take(10)
        .collect();
    if visible.is_empty() && code.is_some() {
        return Ok(tr(locale, "scrape_unknown_locale", &[]));
    }
    for status in &visible {
        let outcome = if status.outcome.starts_with("HTTP ") {
            status.outcome.clone()
        } else {
            tr(locale, &format!("scrape_outcome_{}", status.outcome), &[])
        };
        report.push(tr(
            locale,
            "scrape_status_locale",
            &[
                ("code", &status.locale),
                ("outcome", &outcome),
                ("failures", &status.failures.to_string()),
                ("attempted", status.attempt.as_deref().unwrap_or("—")),
                ("success", status.success.as_deref().unwrap_or("—")),
            ],
        ));
    }
    if code.is_none() && failed > visible.len() {
        report.push(tr(
            locale,
            "scrape_status_more",
            &[("count", &(failed - visible.len()).to_string())],
        ));
    }
    Ok(report.join("\n\n"))
}

fn label(sub: &db::Subscription) -> String {
    sub.payload["chat_username"]
        .as_str()
        .or_else(|| sub.payload["chat_name"].as_str())
        .map(str::to_owned)
        .unwrap_or_else(|| sub.chat.to_string())
}
fn matches_sub(sub: &db::Subscription, query: &str) -> bool {
    query == sub.chat.to_string() || label(sub).eq_ignore_ascii_case(query.trim_start_matches('@'))
}

fn hash_report(conn: &Connection, locale: &str, query: &str) -> Result<String> {
    if query.is_empty() {
        let current = db::releases(conn, locale)?;
        return Ok(current
            .into_iter()
            .take(10)
            .map(|r| format!("{} · {}\n{}", r.name, r.date, db::hash(r.signature())))
            .collect::<Vec<_>>()
            .join("\n\n"));
    }
    let entries = db::subscriptions(conn)?
        .into_iter()
        .filter(|sub| query == "subscribers" || matches_sub(sub, query))
        .map(|sub| {
            let hash = sub.payload["last_notified_update_hash"]
                .as_str()
                .map(str::to_owned)
                .or_else(|| {
                    sub.payload["last_notified_update_signature"]
                        .as_str()
                        .map(db::hash)
                })
                .unwrap_or_else(|| tr(locale, "hash_not_available", &[]));
            format!("{} · {}", label(&sub), hash)
        })
        .collect::<Vec<_>>();
    Ok(if entries.is_empty() {
        tr(locale, "hash_subscriber_not_found", &[("name", query)])
    } else {
        entries.join("\n")
    })
}

fn force(conn: &mut Connection, api: &Api, args: &[&str], locale: &str) -> Result<String> {
    if args == ["updates"] {
        let mut catalog = BTreeMap::new();
        for sub in db::subscriptions(conn)? {
            if !catalog.contains_key(sub.locale()) {
                catalog.insert(sub.locale().to_owned(), db::releases(conn, sub.locale())?);
            }
        }
        let result = deliver(
            conn,
            api,
            &Delivery {
                ids: Vec::new(),
                catalog,
                identities: BTreeMap::new(),
            },
            true,
        )?;
        let key = if result.failed == 0 {
            "force_updates_success"
        } else {
            "force_updates_partial_failure"
        };
        return Ok(tr(
            locale,
            key,
            &[
                ("notified", &result.sent.to_string()),
                ("up_to_date", &result.unchanged.to_string()),
                ("recovered", "0"),
                ("skipped", &result.skipped.to_string()),
                ("failed", &result.failed.to_string()),
            ],
        ));
    }
    let [query, digest] = args else {
        return Ok(tr(locale, "force_usage", &[]));
    };
    let Some(release) = db::release_by_hash(conn, &digest.to_lowercase())? else {
        return Ok(tr(locale, "force_hash_not_found", &[("hash", digest)]));
    };
    let mut count = 0;
    let tx = conn.transaction()?;
    for mut sub in db::subscriptions(&tx)? {
        if *query == "all" || matches_sub(&sub, query) {
            sub.payload["last_notified_update_hash"] = json!(digest.to_lowercase());
            sub.payload["last_notified_update_signature"] = json!(release.signature());
            sub.payload["last_notified_at"] = json!(db::now());
            sub.payload["last_update_signature"] = json!(release.signature());
            if let Some(data) = sub.payload.as_object_mut() {
                data.remove("last_update_block_hash");
            }
            db::save_subscription(&tx, &sub)?;
            count += 1;
        }
    }
    tx.commit()?;
    Ok(if count == 0 {
        tr(locale, "force_subscriber_not_found", &[("name", query)])
    } else {
        tr(
            locale,
            "force_success",
            &[("count", &count.to_string()), ("hash", digest)],
        )
    })
}

fn handle(
    conn: &mut Connection,
    api: &Api,
    config: &Config,
    sampler: &resources::Sampler,
    username: &str,
    update: &Value,
) -> Result<()> {
    if let Some(change) = update.get("my_chat_member") {
        if matches!(
            change["new_chat_member"]["status"].as_str(),
            Some("left" | "kicked")
        ) {
            if let Some(id) = change["chat"]["id"].as_i64() {
                if let Some(mut sub) = db::subscription(conn, id)? {
                    sub.payload["active"] = json!(false);
                    db::save_subscription(conn, &sub)?;
                }
            }
        }
        return Ok(());
    }
    let message = update
        .get("message")
        .or_else(|| update.get("channel_post"))
        .unwrap_or(&Value::Null);
    let chat = &message["chat"];
    let (Some(chat_id), Some(text)) = (chat["id"].as_i64(), message["text"].as_str()) else {
        return Ok(());
    };
    let mut pieces = text.split_whitespace();
    let Some(command) = pieces.next().and_then(|v| v.strip_prefix('/')) else {
        return Ok(());
    };
    let command = match command.split_once('@') {
        Some((name, bot)) if bot.eq_ignore_ascii_case(username) => name,
        Some(_) => return Ok(()),
        None => command,
    };
    let args = pieces.collect::<Vec<_>>();
    let query = args.join(" ");
    let existing = db::subscription(conn, chat_id)?;
    let locale = existing
        .as_ref()
        .map(|sub| sub.locale().to_owned())
        .unwrap_or_else(|| {
            let language = message["from"]["language_code"].as_str().unwrap_or("en");
            if language.starts_with("es") {
                "es-es".into()
            } else {
                "en-us".into()
            }
        });
    let admin = config.admin.is_some() && message["from"]["id"].as_i64() == config.admin;
    if !PUBLIC.contains(&command) && !(admin && ADMIN.contains(&command)) {
        let suggest = PUBLIC
            .iter()
            .chain(ADMIN.iter().filter(|_| admin))
            .map(|candidate| (*candidate, strsim::levenshtein(command, candidate)))
            .filter(|(_, distance)| *distance <= 2)
            .min_by_key(|(_, distance)| *distance);
        return api.send(
            chat_id,
            &match suggest {
                Some((value, _)) => tr(
                    &locale,
                    "unknown_command_with_suggestion",
                    &[("command", command), ("suggestion", value)],
                ),
                None => tr(
                    &locale,
                    "unknown_command_no_suggestion",
                    &[("command", command)],
                ),
            },
        );
    }
    match command {
        "start" => {
            let is_new = existing.as_ref().is_none_or(|sub| !sub.active());
            let mut sub = subscriber(chat, existing, chat_id);
            sub.payload["active"] = json!(true);
            let code = sub.locale().to_owned();
            db::save_subscription(conn, &sub)?;
            api.send(
                chat_id,
                &tr(
                    &code,
                    "start_welcome",
                    &[("display_name", language_name(&code))],
                ),
            )?;
            if is_new {
                let updates = db::releases(conn, &code)?;
                let recent = &updates[..updates.len().min(10)];
                if !recent.is_empty() {
                    api.send(
                        chat_id,
                        &release_text(
                            &tr(
                                &code,
                                "recent_updates_header",
                                &[("count", &recent.len().to_string())],
                            ),
                            recent,
                        ),
                    )?;
                    db::remember_delivery(conn, &mut sub, &updates, recent)?;
                }
            }
        }
        "stop" => {
            if let Some(mut sub) = existing {
                sub.payload["active"] = json!(false);
                db::save_subscription(conn, &sub)?;
                api.send(chat_id, &tr(&locale, "stop_confirmation", &[]))?;
            } else {
                api.send(chat_id, &tr(&locale, "not_subscribed", &[]))?;
            }
        }
        "updates" => recent(conn, api, chat_id, &locale, &query)?,
        "language" => {
            let available = db::languages(conn)?;
            if query.is_empty() {
                if available.is_empty() {
                    api.send(chat_id, &tr(&locale, "language_not_available", &[]))?;
                } else {
                    api.send(
                        chat_id,
                        &format!(
                            "{}{}{}",
                            tr(&locale, "language_list_header", &[]),
                            available
                                .keys()
                                .map(|code| format!("{code} · {}", language_name(code)))
                                .collect::<Vec<_>>()
                                .join("\n"),
                            tr(
                                &locale,
                                "language_list_footer",
                                &[("count", &available.len().to_string())]
                            )
                        ),
                    )?;
                }
            } else {
                let code = query.to_ascii_lowercase();
                if !available.contains_key(&code) {
                    api.send(
                        chat_id,
                        &tr(
                            &locale,
                            "language_not_found",
                            &[("language_code", &code), ("display_name", &code)],
                        ),
                    )?;
                } else {
                    let mut sub = subscriber(chat, existing, chat_id);
                    let changing = sub.locale() != code;
                    sub.payload["language_code"] = json!(code);
                    if changing {
                        if let Some(data) = sub.payload.as_object_mut() {
                            for key in [
                                "last_update_id",
                                "last_update_signature",
                                "last_update_block_hash",
                                "last_notified_update_hash",
                                "last_notified_update_signature",
                                "last_notified_at",
                            ] {
                                data.remove(key);
                            }
                        }
                    }
                    db::save_subscription(conn, &sub)?;
                    api.send(
                        chat_id,
                        &tr(
                            &code,
                            if sub.active() {
                                "language_updated"
                            } else {
                                "language_not_subscribed"
                            },
                            &[("display_name", language_name(&code))],
                        ),
                    )?;
                    if changing && sub.active() {
                        let current = db::releases(conn, &code)?;
                        db::remember_delivery(conn, &mut sub, &current, &[])?;
                    }
                }
            }
        }
        "about" => api.send(chat_id, &tr(&locale, "about_message", &[]))?,
        "help" => {
            let keys = [
                "help_title",
                "help_commands",
                "help_start",
                "help_stop",
                "help_updates",
                "help_updates_tag",
                "help_language",
                "help_about",
                "help_version",
                "help_help",
                "help_how_it_works",
                "help_description",
                "help_get_started",
            ];
            let mut text: String = keys.iter().map(|key| tr(&locale, key, &[])).collect();
            if admin {
                text.push_str("\n\n");
                for key in [
                    "help_commands_admin",
                    "help_rebuild",
                    "help_stat",
                    "help_subscribers",
                    "help_hash",
                    "help_force",
                ] {
                    text.push_str(&tr(&locale, key, &[]));
                }
                text.push_str("\n/stat locales [locale] · /rebuild failed · /rebuild <locale>");
            }
            api.send(chat_id, &text)?;
        }
        "version" => {
            let mut text = tr(
                &locale,
                "version_message",
                &[("version", env!("CARGO_PKG_VERSION"))],
            );
            if query.eq_ignore_ascii_case("verbose") {
                let changelog = include_str!("../CHANGELOG.md");
                if let Some(entry) = changelog.split("\n## ").nth(1) {
                    text.push_str("\n\n");
                    text.push_str(entry.trim());
                }
            }
            api.send(chat_id, &text)?;
        }
        "stat" => {
            let text = if chat["type"] != "private" {
                tr(&locale, "stat_private", &[])
            } else if let ["locales"] | ["locales", _] = args.as_slice() {
                locale_status(conn, &locale, args.get(1).copied())?
            } else if args.is_empty() {
                resources::report(conn, locale.starts_with("es"))?
            } else {
                tr(&locale, "stat_usage", &[])
            };
            api.send(chat_id, &text)?;
        }
        "rebuild" => {
            let selection = match args.as_slice() {
                [] => monitor::Selection::All,
                ["failed"] => monitor::Selection::Failed,
                [code] => monitor::Selection::Locale(code),
                _ => return api.send(chat_id, &tr(&locale, "rebuild_usage", &[])),
            };
            api.send(chat_id, &tr(&locale, "rebuild_started", &[]))?;
            let _phase = sampler.phase("scraping");
            match monitor::scan(config, selection, true) {
                Ok((0, 0)) => api.send(chat_id, &tr(&locale, "scrape_no_failures", &[]))?,
                Ok((_, 0)) => api.send(chat_id, &tr(&locale, "rebuild_success", &[]))?,
                Ok((count, failed)) => api.send(
                    chat_id,
                    &format!("{} ({failed}/{count})", tr(&locale, "rebuild_error", &[])),
                )?,
                Err(error) => {
                    log::warn!("manual refresh failed: {error:#}");
                    api.send(chat_id, &tr(&locale, "rebuild_error", &[]))?;
                }
            }
        }
        "subscribers" => {
            let subscribers = db::subscriptions(conn)?;
            let count = |kind: &str| {
                subscribers
                    .iter()
                    .filter(|sub| sub.payload["chat_type"] == kind)
                    .count()
            };
            let total = subscribers.len();
            let channels = count("channel");
            let groups = count("group") + count("supergroup");
            let text = format!(
                "{}\n{}{}{}",
                tr(
                    &locale,
                    "subscribers_active_total",
                    &[("total", &total.to_string())]
                ),
                tr(
                    &locale,
                    "subscribers_users",
                    &[("users", &(total - channels - groups).to_string())]
                ),
                tr(
                    &locale,
                    "subscribers_channels",
                    &[("channels", &channels.to_string())]
                ),
                tr(
                    &locale,
                    "subscribers_groups",
                    &[("groups", &groups.to_string())]
                )
            );
            api.send(chat_id, &text)?;
        }
        "hash" => {
            let report = hash_report(conn, &locale, &query)?;
            api.send(
                chat_id,
                if report.is_empty() {
                    "No updates yet."
                } else {
                    &report
                },
            )?;
        }
        "force" => api.send(chat_id, &force(conn, api, &args, &locale)?)?,
        _ => unreachable!("command membership checked above"),
    }
    Ok(())
}

pub fn run(config: &Config, token: &str, stop: &AtomicBool) -> Result<()> {
    let api = Api::new(token)?;
    let bot = api
        .call("getMe", &json!({}))
        .context("validating Telegram bot credentials")?;
    let username = bot["username"].as_str().unwrap_or_default();
    let mut conn = db::open(&config.database)?;
    conn.execute(
        "UPDATE jobs SET status='pending' WHERE job_type='updates' AND status='processing'",
        [],
    )?;
    let sampler = resources::Sampler::start("bot", &config.database);
    let mut offset = 0;
    let mut next = Instant::now();
    while !stop.load(Ordering::Relaxed) {
        if Instant::now() >= next {
            if let Err(error) = queued(&mut conn, &api, &sampler) {
                log::error!("queued deliveries: {error:#}");
            }
            if let Some(admin) = config.admin {
                if let Err(error) = error_alerts(&mut conn, &api, admin) {
                    log::warn!("scraping alert: {error}");
                }
                if let Err(error) = resources::check_alerts(&conn, |text| api.send(admin, text)) {
                    log::warn!("resource alert: {error}");
                }
            }
            next = Instant::now() + Duration::from_secs(30);
        }
        match api.call("getUpdates",&json!({"offset":offset,"timeout":10,"allowed_updates":["message","channel_post","my_chat_member"]})) {
            Ok(updates)=> {
                for update in updates.as_array().into_iter().flatten() {
                    if let Err(error)=handle(&mut conn,&api,config,&sampler,username,update) {log::warn!("handling update failed: {error:#}");}
                    if let Some(id)=update["update_id"].as_i64() {offset=offset.max(id+1);}
                }
            }
            Err(error)=>{log::warn!("Telegram polling: {error}");crate::wait(stop,Duration::from_secs(5));}
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{Reply, Server};
    #[test]
    fn chunk_boundaries_preserve_unicode() {
        let input = "🚨".repeat(2410);
        let pieces = chunks(&input);
        assert_eq!(pieces.concat(), input);
        assert!(pieces
            .iter()
            .all(|part| part.encode_utf16().count() <= 4000));
    }
    #[test]
    fn translation_falls_back_to_base_language() {
        assert!(tr("es-cl", "help_stat", &[]).contains("Ver uso de CPU"));
        assert!(tr("not-a-locale", "help_stat", &[]).contains("CPU and memory"));
    }

    #[test]
    fn delivers_catalog_job_once_and_keeps_stats_private() {
        let directory = tempfile::tempdir().unwrap();
        let config = Config {
            database: directory.path().join("runtime.db"),
            token: None,
            admin: Some(42),
            url: "https://example.test".into(),
            seconds: 30,
            spread: 0,
        };
        db::initialize(&config.database).unwrap();
        let mut conn = db::open(&config.database).unwrap();
        let requests = std::sync::Arc::new(Mutex::new(Vec::new()));
        let captured = requests.clone();
        let server = Server::spawn(move |request| {
            let body: Value = serde_json::from_slice(&request.body).unwrap();
            captured.lock().unwrap().push((request.path, body));
            Reply {
                status: "200 OK",
                headers: "Content-Type: application/json\r\n",
                body: json!({"ok":true,"result":true}).to_string(),
            }
        });
        let api = Api {
            client: monitor::client().unwrap(),
            base: format!("{}/", server.url),
        };
        let sampler = resources::Sampler::start("bot", &config.database);
        let code = "en-us";
        let url = "https://example.test/en-us/100100";
        db::save_languages(&mut conn, &BTreeMap::from([(code.into(), url.into())])).unwrap();
        let old = db::Release {
            id: 1,
            name: "iOS 30.0".into(),
            target: "iPhone".into(),
            date: "2026-12-12".into(),
            url: None,
        };
        db::save_catalog(
            &mut conn,
            code,
            url,
            std::slice::from_ref(&old),
            (None, None),
            false,
        )
        .unwrap();
        let update = |user: i64, chat_type: &str, text: &str| {
            json!({"message":{
                "from":{"id":user},"chat":{"id":user,"type":chat_type},"text":text
            }})
        };
        handle(
            &mut conn,
            &api,
            &config,
            &sampler,
            "example",
            &update(42, "private", "/start"),
        )
        .unwrap();
        requests.lock().unwrap().clear();

        let inserted = db::Release {
            id: 2,
            name: "Backfilled release".into(),
            target: "Mac".into(),
            date: "2026-12-10".into(),
            url: None,
        };
        db::save_catalog(&mut conn, code, url, &[old, inserted], (None, None), false).unwrap();
        queued(&mut conn, &api, &sampler).unwrap();
        queued(&mut conn, &api, &sampler).unwrap();
        let stored = db::subscription(&conn, 42).unwrap().unwrap();
        assert!(stored.payload["last_notified_update_signature"]
            .as_str()
            .unwrap()
            .contains("Backfilled release"));
        let calls = requests.lock().unwrap();
        assert_eq!(calls.len(), 1);
        assert!(calls[0].1["text"]
            .as_str()
            .unwrap()
            .contains("Backfilled release"));
        drop(calls);

        handle(
            &mut conn,
            &api,
            &config,
            &sampler,
            "example",
            &update(91, "private", "/stat"),
        )
        .unwrap();
        handle(
            &mut conn,
            &api,
            &config,
            &sampler,
            "example",
            &update(42, "group", "/stat"),
        )
        .unwrap();
        handle(
            &mut conn,
            &api,
            &config,
            &sampler,
            "example",
            &update(42, "private", "/stat"),
        )
        .unwrap();
        let calls = requests.lock().unwrap();
        assert!(calls[1].1["text"]
            .as_str()
            .unwrap()
            .contains("Unknown command"));
        assert!(calls[2].1["text"]
            .as_str()
            .unwrap()
            .contains("private chat"));
        assert!(calls[3].1["text"]
            .as_str()
            .unwrap()
            .contains("Resource usage"));
    }
}
