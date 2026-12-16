use anyhow::{anyhow, Context, Result};
use chrono::{SecondsFormat, Utc};
use rusqlite::{params, Connection, OptionalExtension, Row, TransactionBehavior};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;
use std::time::Duration;
use unicode_normalization::UnicodeNormalization;

pub fn now() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Micros, false)
}
pub fn hash(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Release {
    #[serde(default)]
    pub id: i64,
    pub name: String,
    #[serde(default)]
    pub target: String,
    #[serde(default)]
    pub date: String,
    pub url: Option<String>,
}

impl Release {
    pub fn signature(&self) -> String {
        format!(
            "{}|{}|{}|{}",
            self.name.trim(),
            self.target.trim(),
            self.date.trim(),
            self.url.as_deref().unwrap_or_default().trim()
        )
    }
    pub fn identity(&self) -> String {
        identity(&self.name, &self.date)
    }
}

fn identity(name: &str, date: &str) -> String {
    let normalized = name.nfkc().collect::<String>();
    let normalized = normalized
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    // Preserve the encoding already stored in queued notification payloads.
    format!("[{}, {}]", json!(normalized), json!(date.trim()))
}

pub fn signature_identity(signature: &str) -> Option<String> {
    let mut parts = signature.splitn(4, '|');
    let name = parts.next()?;
    let date = parts.nth(1)?;
    parts.next()?;
    Some(identity(name, date))
}

pub fn open(path: &Path) -> Result<Connection> {
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        std::fs::create_dir_all(parent)?;
    }
    let conn = Connection::open(path).with_context(|| format!("opening {}", path.display()))?;
    conn.busy_timeout(Duration::from_secs(5))?;
    conn.pragma_update(None, "foreign_keys", true)?;
    Ok(conn)
}

pub fn initialize(path: &Path) -> Result<()> {
    let mut conn = open(path)?;
    conn.pragma_update(None, "journal_mode", "WAL")?;
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute_batch(include_str!("schema.sql"))?;
    let version: i64 = tx.pragma_query_value(None, "user_version", |row| row.get(0))?;
    if version == 0 {
        if let Some(parent) = path.parent() {
            import_legacy(&tx, parent)?;
        }
    }
    if version < 4 {
        tx.pragma_update(None, "user_version", 4)?;
    }
    tx.commit()?;
    Ok(())
}

fn optional_json(path: &Path) -> Result<Value> {
    match fs::read(path) {
        Ok(bytes) => {
            serde_json::from_slice(&bytes).with_context(|| format!("reading {}", path.display()))
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(Value::Null),
        Err(error) => Err(error.into()),
    }
}

fn import_legacy(conn: &Connection, dir: &Path) -> Result<()> {
    let urls = optional_json(&dir.join("language_urls.json"))?;
    let names = optional_json(&dir.join("language_names.json"))?;
    let tracking = optional_json(&dir.join("updates_tracking.json"))?;
    let mut codes = BTreeSet::new();
    for data in [&urls, &names, &tracking] {
        if let Some(map) = data.as_object() {
            codes.extend(map.keys().cloned());
        }
    }
    let updates = dir.join("updates");
    if updates.is_dir() {
        for entry in fs::read_dir(&updates)? {
            let path = entry?.path();
            if path.extension().and_then(|s| s.to_str()) == Some("json") {
                if let Some(code) = path.file_stem().and_then(|s| s.to_str()) {
                    codes.insert(code.to_owned());
                }
            }
        }
    }
    let stamp = now();
    for code in codes {
        if !code.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
            return Err(anyhow!("invalid locale in older runtime data: {code}"));
        }
        let source = urls[&code]
            .as_str()
            .or(tracking[&code]["url"].as_str())
            .unwrap_or_default();
        conn.execute("INSERT OR IGNORE INTO languages(code,display_name,source_url,current_table_hash,updated_at)
            VALUES(?1,?2,?3,?4,?5)",params![code,names[&code].as_str(),source,tracking[&code]["hash"].as_str(),stamp])?;
        let rows = optional_json(&updates.join(format!("{code}.json")))?;
        for (position, item) in rows.as_array().into_iter().flatten().enumerate() {
            let string = |key: &str| item[key].as_str().unwrap_or_default().to_owned();
            let release = Release {
                id: position as i64 + 1,
                name: string("name"),
                target: string("target"),
                date: string("date"),
                url: item["url"].as_str().map(str::to_owned),
            };
            let sig = release.signature();
            conn.execute(
                "INSERT OR IGNORE INTO localized_updates(language_code,source_position,name,target,
                release_date,info_url,signature,update_hash,first_seen_at,last_seen_at)
                VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?9)",
                params![
                    code,
                    position,
                    release.name,
                    release.target,
                    release.date,
                    release.url,
                    sig,
                    hash(&sig),
                    stamp
                ],
            )?;
        }
    }
    let subscriptions = optional_json(&dir.join("subscriptions.json"))?;
    for (chat, payload) in subscriptions.as_object().into_iter().flatten() {
        save_subscription(
            conn,
            &Subscription {
                chat: chat.parse()?,
                payload: payload.clone(),
            },
        )?;
    }
    let blocks = optional_json(&dir.join("update_blocks.json"))?;
    for (locale, entries) in blocks.as_object().into_iter().flatten() {
        for (digest, block) in entries.as_object().into_iter().flatten() {
            if let Some(signatures) = block["update_signatures"].as_array() {
                let signatures = signatures
                    .iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>();
                if conn.execute("INSERT OR IGNORE INTO update_blocks(language_code,block_hash,update_count,created_at)
                    VALUES(?1,?2,?3,?4)",params![locale,digest,signatures.len(),stamp])?>0 {
                    let id=conn.last_insert_rowid();
                    for (position, sig) in signatures.iter().enumerate() {
                        conn.execute("INSERT INTO update_block_items(block_id,position,update_signature) VALUES(?1,?2,?3)",
                            params![id,position,sig])?;
                    }
                }
            }
        }
    }
    for name in [
        "new_updates_trigger.processing.json",
        "new_updates_trigger.json",
    ] {
        let trigger = optional_json(&dir.join(name))?;
        if trigger["updated_languages"]
            .as_array()
            .is_some_and(|value| !value.is_empty())
        {
            conn.execute("INSERT INTO jobs(job_type,status,payload_json,created_at) VALUES('updates','pending',?1,?2)",
                params![trigger.to_string(),stamp])?;
        }
    }
    let errors = optional_json(&dir.join("scraping_errors_trigger.json"))?;
    for item in errors["errors"].as_array().into_iter().flatten() {
        conn.execute("INSERT INTO scraping_errors(occurred_at,source,message,context_json) VALUES(?1,?2,?3,?4)",
            params![item["timestamp"].as_str().unwrap_or(&stamp),item["source"].as_str().unwrap_or("unknown"),
                item["message"].as_str().unwrap_or(""),item["context"].to_string()])?;
    }
    Ok(())
}

pub fn languages(conn: &Connection) -> Result<BTreeMap<String, String>> {
    let mut stmt = conn.prepare("SELECT code, source_url FROM languages ORDER BY code")?;
    let mapped = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
    Ok(mapped.collect::<rusqlite::Result<_>>()?)
}

pub fn save_languages(conn: &mut Connection, urls: &BTreeMap<String, String>) -> Result<()> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    for (code, url) in urls {
        tx.execute("INSERT INTO languages(code, source_url, updated_at) VALUES (?1,?2,?3)
            ON CONFLICT(code) DO UPDATE SET source_url=excluded.source_url, updated_at=excluded.updated_at
            WHERE languages.source_url<>excluded.source_url", params![code,url,now()])?;
    }
    tx.commit()?;
    Ok(())
}

pub fn releases(conn: &Connection, locale: &str) -> Result<Vec<Release>> {
    let mut stmt = conn.prepare(
        "SELECT source_position+1,name,target,release_date,info_url
        FROM localized_updates WHERE language_code=?1 AND is_current=1 ORDER BY source_position",
    )?;
    let mapped = stmt.query_map([locale], read_release)?;
    Ok(mapped.collect::<rusqlite::Result<_>>()?)
}

fn read_release(row: &Row<'_>) -> rusqlite::Result<Release> {
    Ok(Release {
        id: row.get(0)?,
        name: row.get(1)?,
        target: row.get(2)?,
        date: row.get::<_, Option<String>>(3)?.unwrap_or_default(),
        url: row.get(4)?,
    })
}

pub fn release_by_hash(conn: &Connection, digest: &str) -> Result<Option<Release>> {
    Ok(conn
        .query_row(
            "SELECT source_position+1,name,target,release_date,info_url
        FROM localized_updates WHERE update_hash=?1 ORDER BY is_current DESC LIMIT 1",
            [digest],
            read_release,
        )
        .optional()?)
}

pub type Validators = (Option<String>, Option<String>);

pub fn validators(conn: &Connection, locale: &str, url: &str) -> Result<Validators> {
    Ok(conn.query_row("SELECT etag,last_modified FROM scrape_validators WHERE language_code=?1 AND source_url=?2",
        params![locale,url], |r| Ok((r.get(0)?,r.get(1)?))).optional()?.unwrap_or_default())
}

pub fn save_status(conn: &Connection, locale: &str, url: &str, outcome: &str) -> Result<()> {
    let stamped = now();
    let success = matches!(outcome, "ok" | "not_modified");
    conn.execute("INSERT INTO scrape_status (language_code,source_url,last_attempt_at,last_success_at,outcome,consecutive_failures)
        SELECT code,source_url,?1,?2,?3,?4 FROM languages WHERE code=?5 AND source_url=?6
        ON CONFLICT(language_code) DO UPDATE SET source_url=excluded.source_url,
        last_attempt_at=excluded.last_attempt_at, outcome=excluded.outcome,
        last_success_at=COALESCE(excluded.last_success_at,scrape_status.last_success_at),
        consecutive_failures=CASE WHEN excluded.consecutive_failures=0 THEN 0
        WHEN excluded.source_url<>scrape_status.source_url THEN 1 ELSE scrape_status.consecutive_failures+1 END",
        params![stamped, success.then_some(stamped.as_str()),outcome, if success {0} else {1},locale,url])?;
    Ok(())
}

pub fn save_failure(
    conn: &Connection,
    locale: &str,
    url: &str,
    outcome: &str,
    detail: &str,
) -> Result<()> {
    save_status(conn, locale, url, outcome)?;
    conn.execute("INSERT INTO scraping_errors(occurred_at,source,message,context_json) VALUES(?1,'monitor',?2,?3)",
        params![now(), detail, json!({"language_code": locale, "url": url}).to_string()])?;
    Ok(())
}

#[derive(Debug)]
pub struct Status {
    pub locale: String,
    pub failures: i64,
    pub outcome: String,
    pub attempt: Option<String>,
    pub success: Option<String>,
}

pub fn statuses(conn: &Connection) -> Result<Vec<Status>> {
    let mut stmt = conn.prepare("SELECT l.code,COALESCE(s.consecutive_failures,0),
        COALESCE(s.outcome,'unknown'),s.last_attempt_at,COALESCE(s.last_success_at,l.last_checked_at)
        FROM languages l LEFT JOIN scrape_status s ON s.language_code=l.code AND s.source_url=l.source_url
        ORDER BY 2 DESC,l.code")?;
    let mapped = stmt.query_map([], |r| {
        Ok(Status {
            locale: r.get(0)?,
            failures: r.get(1)?,
            outcome: r.get(2)?,
            attempt: r.get(3)?,
            success: r.get(4)?,
        })
    })?;
    Ok(mapped.collect::<rusqlite::Result<_>>()?)
}

pub fn save_catalog(
    conn: &mut Connection,
    locale: &str,
    url: &str,
    releases: &[Release],
    validators: Validators,
    force: bool,
) -> Result<usize> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (current_url, old_hash): (String, Option<String>) = tx.query_row(
        "SELECT source_url,current_table_hash FROM languages WHERE code=?1",
        [locale],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    if current_url != url {
        return Err(anyhow!("catalog URL changed for {locale}"));
    }
    let digest = hash(serde_json::to_vec(releases)?);
    let changed = old_hash.as_deref() != Some(&digest);
    let seen_at = now();
    let mut additions = BTreeSet::new();
    if changed || force {
        let previous = {
            let mut stmt = tx.prepare(
                "SELECT DISTINCT name,release_date FROM localized_updates WHERE language_code=?1",
            )?;
            let rows = stmt.query_map([locale], |r| {
                Ok(identity(
                    &r.get::<_, String>(0)?,
                    &r.get::<_, Option<String>>(1)?.unwrap_or_default(),
                ))
            })?;
            rows.collect::<rusqlite::Result<BTreeSet<_>>>()?
        };
        tx.execute(
            "UPDATE localized_updates SET is_current=0 WHERE language_code=?1 AND is_current=1",
            [locale],
        )?;
        let mut insert = tx.prepare("INSERT INTO localized_updates(language_code,source_position,name,target,release_date,info_url,
            signature,update_hash,first_seen_at,last_seen_at) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?9)
            ON CONFLICT(language_code,signature) DO UPDATE SET source_position=excluded.source_position,
            last_seen_at=excluded.last_seen_at,is_current=1")?;
        for (position, release) in releases.iter().enumerate() {
            let key = release.identity();
            if !previous.contains(&key) {
                additions.insert(key);
            }
            let signature = release.signature();
            insert.execute(params![
                locale,
                position,
                release.name,
                release.target,
                release.date,
                release.url,
                signature,
                hash(&signature),
                seen_at
            ])?;
        }
        tx.execute("UPDATE languages SET current_table_hash=?1,last_checked_at=?2,updated_at=?2 WHERE code=?3",
            params![digest,seen_at,locale])?;
    }
    if !additions.is_empty() {
        let payload = json!({"updated_languages":[locale],"release_identities":additions,"observed_at":seen_at});
        tx.execute("INSERT INTO jobs(job_type,status,payload_json,created_at) VALUES('updates','pending',?1,?2)",
            params![payload.to_string(),seen_at])?;
    }
    if validators == (None, None) {
        tx.execute(
            "DELETE FROM scrape_validators WHERE language_code=?1",
            [locale],
        )?;
    } else {
        tx.execute("INSERT INTO scrape_validators(language_code,source_url,etag,last_modified) VALUES(?1,?2,?3,?4)
            ON CONFLICT(language_code) DO UPDATE SET source_url=excluded.source_url,etag=excluded.etag,last_modified=excluded.last_modified",
            params![locale,url,validators.0,validators.1])?;
    }
    save_status(&tx, locale, url, "ok")?;
    tx.commit()?;
    Ok(additions.len())
}

#[derive(Debug)]
pub struct Subscription {
    pub chat: i64,
    pub payload: Value,
}
impl Subscription {
    pub fn locale(&self) -> &str {
        self.payload["language_code"].as_str().unwrap_or("en-us")
    }
    pub fn active(&self) -> bool {
        self.payload["active"].as_bool().unwrap_or(false)
    }
}

pub fn subscription(conn: &Connection, chat: i64) -> Result<Option<Subscription>> {
    let payload: Option<String> = conn
        .query_row(
            "SELECT payload_json FROM subscriptions WHERE chat_id=?1",
            [chat.to_string()],
            |r| r.get(0),
        )
        .optional()?;
    payload
        .map(|raw| {
            Ok(Subscription {
                chat,
                payload: serde_json::from_str(&raw)?,
            })
        })
        .transpose()
}

pub fn subscriptions(conn: &Connection) -> Result<Vec<Subscription>> {
    let mut stmt = conn.prepare(
        "SELECT chat_id,payload_json FROM subscriptions WHERE active=1 ORDER BY chat_id",
    )?;
    let rows = stmt.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?;
    rows.map(|row| {
        let (id, raw) = row?;
        Ok(Subscription {
            chat: id.parse()?,
            payload: serde_json::from_str(&raw)?,
        })
    })
    .collect()
}

pub fn save_subscription(conn: &Connection, sub: &Subscription) -> Result<()> {
    conn.execute("INSERT INTO subscriptions(chat_id,language_code,active,chat_username,payload_json,updated_at)
        VALUES(?1,?2,?3,?4,?5,?6) ON CONFLICT(chat_id) DO UPDATE SET language_code=excluded.language_code,
        active=excluded.active,chat_username=excluded.chat_username,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
        params![sub.chat.to_string(),sub.locale(),sub.active(),sub.payload["chat_username"].as_str(),
            sub.payload.to_string(),now()])?;
    Ok(())
}

fn register_block(conn: &Connection, locale: &str, releases: &[Release]) -> Result<String> {
    let signatures: Vec<_> = releases.iter().map(Release::signature).collect();
    let digest = hash(serde_json::to_vec(&signatures)?);
    if conn.execute("INSERT OR IGNORE INTO update_blocks(language_code,block_hash,update_count,created_at) VALUES(?1,?2,?3,?4)",
        params![locale,digest,signatures.len(),now()])? > 0 {
        let id = conn.last_insert_rowid();
        for (position, sig) in signatures.iter().enumerate() {
            conn.execute("INSERT INTO update_block_items(block_id,position,update_signature) VALUES(?1,?2,?3)",
                params![id,position,sig])?;
        }
    }
    Ok(digest)
}

pub fn remember_delivery(
    conn: &mut Connection,
    sub: &mut Subscription,
    current: &[Release],
    delivered: &[Release],
) -> Result<()> {
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let previous = sub.payload.clone();
    if let Some(saved) = subscription(&tx, sub.chat)? {
        if saved.payload != previous {
            return Ok(());
        }
    } else {
        return Ok(());
    }
    let locale = sub.locale().to_owned();
    if let Some(newest) = current.first() {
        sub.payload["last_update_signature"] = json!(newest.signature());
        sub.payload["last_update_id"] = json!(newest.id);
        sub.payload["last_update_block_hash"] = json!(register_block(&tx, &locale, current)?);
    }
    if let Some(newest) = delivered.first() {
        let signature = newest.signature();
        sub.payload["last_notified_update_hash"] = json!(hash(&signature));
        sub.payload["last_notified_update_signature"] = json!(signature);
        sub.payload["last_notified_at"] = json!(now());
        let block = register_block(&tx, &locale, delivered)?;
        if !sub.payload["notified_update_blocks"].is_array() {
            sub.payload["notified_update_blocks"] = json!([]);
        }
        if let Some(history) = sub.payload["notified_update_blocks"].as_array_mut() {
            if !history.iter().any(|item| {
                item["hash"].as_str() == Some(&block)
                    && item["language_code"].as_str() == Some(&locale)
            }) {
                history.push(json!({"language_code":locale,"hash":block,"count":delivered.len()}));
            }
        }
    }
    save_subscription(&tx, sub)?;
    tx.commit()?;
    Ok(())
}

pub fn block_identities(conn: &Connection, locale: &str, digest: &str) -> Result<BTreeSet<String>> {
    let mut stmt = conn.prepare("SELECT i.update_signature FROM update_blocks b JOIN update_block_items i ON b.id=i.block_id
        WHERE b.language_code=?1 AND b.block_hash=?2")?;
    let rows = stmt.query_map(params![locale, digest], |r| r.get::<_, String>(0))?;
    Ok(rows
        .collect::<rusqlite::Result<Vec<_>>>()?
        .iter()
        .filter_map(|s| signature_identity(s))
        .collect())
}

pub fn resource_state(conn: &Connection, key: &str) -> Result<Option<Value>> {
    let raw: Option<String> = conn
        .query_row(
            "SELECT payload_json FROM resource_state WHERE key=?1",
            [key],
            |r| r.get(0),
        )
        .optional()?;
    raw.map(|raw| Ok(serde_json::from_str(&raw)?)).transpose()
}

pub fn save_resource_state(conn: &Connection, key: &str, value: &Value) -> Result<()> {
    conn.execute(
        "INSERT INTO resource_state(key,payload_json) VALUES(?1,?2)
        ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json",
        params![key, value.to_string()],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn imports_legacy_subscriptions_and_preserves_the_source() {
        let dir = tempfile::tempdir().unwrap();
        let files = dir.path();
        let path = files.join("crazyones.db");
        let subs = files.join("subscriptions.json");
        fs::write(&subs,br#"{"17":{"active":true,"language_code":"es-cl","last_update_signature":"Name|Target|2026-12-01|URL"}}"#).unwrap();
        initialize(&path).unwrap();
        initialize(&path).unwrap();
        let conn = open(&path).unwrap();
        assert!(subs.exists());
        assert_eq!(subscriptions(&conn).unwrap().len(), 1);
        let sub = subscription(&conn, 17).unwrap().unwrap();
        assert_eq!(sub.locale(), "es-cl");
        assert_eq!(
            sub.payload["last_update_signature"],
            "Name|Target|2026-12-01|URL"
        );
    }

    #[test]
    fn adds_regional_status_to_an_existing_database() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("runtime.db");
        initialize(&path).unwrap();
        let conn = open(&path).unwrap();
        save_subscription(
            &conn,
            &Subscription {
                chat: 21,
                payload: json!({"active":true,"language_code":"ar-kw"}),
            },
        )
        .unwrap();
        conn.execute_batch("DROP TABLE scrape_status; PRAGMA user_version=3;")
            .unwrap();
        drop(conn);
        initialize(&path).unwrap();
        let conn = open(&path).unwrap();
        assert!(statuses(&conn).unwrap().is_empty());
        assert_eq!(subscription(&conn, 21).unwrap().unwrap().locale(), "ar-kw");
    }
}
