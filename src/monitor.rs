use crate::{db, Config};
use anyhow::{anyhow, bail, Context, Result};
use chrono::NaiveDate;
use regex::Regex;
use reqwest::blocking::{Client, Response};
use reqwest::header::{ETAG, IF_MODIFIED_SINCE, IF_NONE_MATCH, LAST_MODIFIED, RETRY_AFTER};
use reqwest::{StatusCode, Url};
use scraper::{ElementRef, Html, Selector};
use std::collections::BTreeMap;
use std::sync::{
    atomic::{AtomicUsize, Ordering},
    LazyLock, Mutex,
};
use std::time::{Duration, Instant, SystemTime};

static MONTHS: LazyLock<BTreeMap<String, u32>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../assets/months.json")).expect("valid month table")
});
static ASIAN_DATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(\d{4})\s*[年년]\s*(\d{1,2})\s*[月월]\s*(\d{1,2})\s*[日일]?$")
        .expect("valid date regex")
});
static NUMERIC_DATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(\d{1,4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,4})\.?$").expect("valid date regex")
});

fn iso_date(year: &str, month: &str, day: &str) -> Option<String> {
    let year: i32 = year.parse().ok()?;
    if !(1900..=2200).contains(&year) {
        return None;
    }
    NaiveDate::from_ymd_opt(year, month.parse().ok()?, day.parse().ok()?).map(|d| d.to_string())
}

fn normalize_date(raw: &str) -> String {
    let raw = raw.trim();
    if let Some(parts) = ASIAN_DATE.captures(raw) {
        if let Some(date) = iso_date(&parts[1], &parts[2], &parts[3]) {
            return date;
        }
    }
    if let Some(parts) = NUMERIC_DATE.captures(raw) {
        let result = if parts[1].len() == 4 {
            iso_date(&parts[1], &parts[2], &parts[3])
        } else {
            iso_date(&parts[3], &parts[2], &parts[1])
        };
        if let Some(date) = result {
            return date;
        }
    }
    let lower = raw.to_lowercase();
    let terms: Vec<_> = lower
        .split(|ch: char| !ch.is_alphanumeric())
        .filter(|s| !s.is_empty())
        .collect();
    let month = terms.iter().find_map(|word| MONTHS.get(*word));
    let year = terms
        .iter()
        .find(|word| word.len() == 4 && word.bytes().all(|b| b.is_ascii_digit()));
    let day = terms
        .iter()
        .find(|word| word.len() < 3 && word.bytes().all(|b| b.is_ascii_digit()));
    if let (Some(month), Some(year), Some(day)) = (month, year, day) {
        if let Some(date) = iso_date(year, &month.to_string(), day) {
            return date;
        }
    }
    raw.to_owned()
}

fn selector(s: &str) -> Selector {
    Selector::parse(s).expect("valid constant selector")
}
fn words(element: ElementRef<'_>) -> String {
    element
        .text()
        .flat_map(str::split_whitespace)
        .collect::<Vec<_>>()
        .join(" ")
}

fn locales(html: &str, base: &Url) -> BTreeMap<String, String> {
    Html::parse_document(html)
        .select(&selector("link[rel~=alternate][hreflang][href]"))
        .filter_map(|node| {
            let code = node.value().attr("hreflang")?.to_ascii_lowercase();
            let url = base.join(node.value().attr("href")?).ok()?;
            (url.host_str() == base.host_str()
                && url.scheme() == base.scheme()
                && (2..=16).contains(&code.len())
                && code
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b == b'-' || b.is_ascii_digit()))
            .then_some((code, url.to_string()))
        })
        .collect()
}

fn parse_releases(html: &str, base: &Url) -> Result<Vec<db::Release>> {
    let doc = Html::parse_document(html);
    let row = selector("tr");
    let td = selector("td");
    let th = selector("th");
    let link = selector("a");
    let table = doc
        .select(&selector(".table-wrapper.gb-table table, table.gb-table"))
        .next()
        .or_else(|| {
            doc.select(&selector("h2.gb-header")).find_map(|heading| {
                heading
                    .next_siblings()
                    .filter_map(ElementRef::wrap)
                    .find(|node| node.value().name() == "table")
            })
        })
        .ok_or_else(|| anyhow!("security updates table not found"))?;
    let mut releases = Vec::new();
    for item in table.select(&row) {
        if item.select(&th).next().is_some() {
            continue;
        }
        let cols: Vec<_> = item.select(&td).take(3).collect();
        if cols.len() != 3 {
            continue;
        }
        let anchor = cols[0].select(&link).next();
        let name = anchor.map(words).unwrap_or_else(|| {
            cols[0]
                .text()
                .map(str::trim)
                .find(|text| !text.is_empty())
                .unwrap_or_default()
                .to_owned()
        });
        if name.is_empty() {
            continue;
        }
        let url = anchor
            .and_then(|a| a.value().attr("href"))
            .and_then(|href| base.join(href).ok())
            .filter(|url| matches!(url.scheme(), "http" | "https"))
            .map(|url| url.to_string());
        releases.push(db::Release {
            id: releases.len() as i64 + 1,
            name,
            url,
            target: words(cols[1]),
            date: normalize_date(&words(cols[2])),
        });
    }
    if releases.is_empty() {
        bail!("security updates table contains no releases");
    }
    Ok(releases)
}

pub fn client() -> Result<Client> {
    Ok(Client::builder()
        .user_agent("CrazyOnes/2.x Apple security release monitor")
        .connect_timeout(Duration::from_secs(5))
        .timeout(Duration::from_secs(35))
        .pool_max_idle_per_host(4)
        .build()?)
}

#[derive(Debug)]
struct FetchFailure {
    outcome: String,
    error: anyhow::Error,
}
type FetchResult<T> = std::result::Result<T, FetchFailure>;

fn retry_after(response: &Response) -> Option<Duration> {
    let value = response.headers().get(RETRY_AFTER)?.to_str().ok()?;
    if let Ok(seconds) = value.parse::<u64>() {
        return Some(Duration::from_secs(seconds));
    }
    httpdate::parse_http_date(value)
        .ok()?
        .duration_since(SystemTime::now())
        .ok()
}

fn fetch(client: &Client, url: &str, validators: &db::Validators) -> FetchResult<Response> {
    for attempt in 1..=3 {
        let mut request = client.get(url);
        if let Some(etag) = &validators.0 {
            request = request.header(IF_NONE_MATCH, etag);
        }
        if let Some(date) = &validators.1 {
            request = request.header(IF_MODIFIED_SINCE, date);
        }
        let backoff = Duration::from_secs(1 << attempt);
        match request.send() {
            Ok(response) => {
                let status = response.status();
                if status.is_success() || status == StatusCode::NOT_MODIFIED {
                    return Ok(response);
                }
                let retriable = status.is_server_error()
                    || matches!(status.as_u16(), 408 | 429)
                    || (status.as_u16() == 400 && attempt == 1);
                let delay = backoff.max(retry_after(&response).unwrap_or_default());
                if attempt < 3 && retriable && delay <= Duration::from_secs(30) {
                    log::warn!("retrying {url} after {status}");
                    std::thread::sleep(delay);
                } else {
                    return Err(FetchFailure {
                        outcome: format!("HTTP {}", status.as_u16()),
                        error: anyhow!("{status} from {}", response.url()),
                    });
                }
            }
            Err(error) => {
                if attempt < 3 && (error.is_timeout() || error.is_connect() || error.is_body()) {
                    std::thread::sleep(backoff);
                } else {
                    return Err(FetchFailure {
                        outcome: "network".into(),
                        error: error.without_url().into(),
                    });
                }
            }
        }
    }
    unreachable!("bounded retry loop always returns")
}

fn scrape_region(
    client: &Client,
    conn: &mut rusqlite::Connection,
    code: &str,
    url: &str,
    force: bool,
) -> FetchResult<usize> {
    let storage = |error| FetchFailure {
        outcome: "storage".into(),
        error,
    };
    let validators = if force {
        (None, None)
    } else {
        db::validators(conn, code, url).map_err(storage)?
    };
    let response = fetch(client, url, &validators)?;
    if response.status() == StatusCode::NOT_MODIFIED {
        if validators == (None, None) {
            return Err(FetchFailure {
                outcome: "HTTP 304".into(),
                error: anyhow!("unexpected conditional response"),
            });
        }
        db::save_status(conn, code, url, "not_modified").map_err(storage)?;
        return Ok(0);
    }
    let final_url = response.url().clone();
    let header = |name| {
        response
            .headers()
            .get(name)
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned)
    };
    let validators = if final_url.as_str() == url {
        (header(ETAG), header(LAST_MODIFIED))
    } else {
        (None, None)
    };
    let body = response.text().map_err(|error| FetchFailure {
        outcome: "network".into(),
        error: error.into(),
    })?;
    let releases = parse_releases(&body, &final_url).map_err(|error| FetchFailure {
        outcome: "extraction".into(),
        error,
    })?;
    db::save_catalog(conn, code, url, &releases, validators, force).map_err(storage)
}

pub enum Selection<'a> {
    All,
    Failed,
    Locale(&'a str),
}

pub fn scan(config: &Config, selection: Selection<'_>, force: bool) -> Result<(usize, usize)> {
    let client = client()?;
    let mut conn = db::open(&config.database)?;
    let mut urls = db::languages(&conn)?;
    match selection {
        Selection::All => {
            let found = (|| {
                let response = fetch(&client, &config.url, &(None, None)).map_err(|e| e.error)?;
                let base = response.url().clone();
                let mut urls = locales(&response.text()?, &base);
                if urls.is_empty() {
                    bail!("no alternate languages found");
                }
                if let Some(code) = base.path_segments().and_then(|mut p| p.next()) {
                    if code.contains('-') {
                        urls.entry(code.to_owned())
                            .or_insert_with(|| base.to_string());
                    }
                }
                Ok::<_, anyhow::Error>(urls)
            })();
            match found {
                Ok(discovered) => {
                    db::save_languages(&mut conn, &discovered)?;
                    urls = discovered;
                }
                Err(error) if !urls.is_empty() => {
                    log::warn!("discovery failed, using saved catalog: {error}")
                }
                Err(error) => return Err(error.context("no saved catalog")),
            }
        }
        Selection::Failed => {
            let status = db::statuses(&conn)?;
            urls.retain(|code, _| status.iter().any(|s| &s.locale == code && s.failures > 0));
        }
        Selection::Locale(code) => {
            urls.retain(|item, _| item == code);
            if urls.is_empty() {
                bail!("unknown locale: {code}");
            }
        }
    }
    if urls.is_empty() {
        return Ok((0, 0));
    }
    let queue = urls.into_iter().collect::<Vec<_>>();
    let count = queue.len();
    let delay = if !force && count > 1 {
        Duration::from_secs_f64((config.spread as f64 / (count - 1) as f64).min(5.0))
    } else {
        Duration::ZERO
    };
    let next = Mutex::new(Instant::now());
    let cursor = AtomicUsize::new(0);
    let failures = AtomicUsize::new(0);
    let published = AtomicUsize::new(0);
    let started = Instant::now();
    std::thread::scope(|scope| -> Result<()> {
        let mut workers = Vec::new();
        for _ in 0..count.min(4) {
            workers.push(scope.spawn(|| -> Result<()> {
                let mut conn = db::open(&config.database)?;
                while let Some((code, url)) = queue.get(cursor.fetch_add(1, Ordering::Relaxed)) {
                    if !delay.is_zero() {
                        let mut next = next
                            .lock()
                            .map_err(|_| anyhow!("scan pacing lock poisoned"))?;
                        std::thread::sleep(next.saturating_duration_since(Instant::now()));
                        *next = Instant::now() + delay;
                    }
                    match scrape_region(&client, &mut conn, code, url, force) {
                        Ok(additions) => {
                            published.fetch_add(additions, Ordering::Relaxed);
                        }
                        Err(failure) => {
                            failures.fetch_add(1, Ordering::Relaxed);
                            let detail = failure.error.to_string();
                            log::warn!("{code} {}: {detail}", failure.outcome);
                            if let Err(error) =
                                db::save_failure(&conn, code, url, &failure.outcome, &detail)
                            {
                                log::error!("could not save scraping failure: {error}");
                            }
                        }
                    }
                }
                Ok(())
            }));
        }
        for worker in workers {
            worker
                .join()
                .map_err(|_| anyhow!("scan worker panicked"))??;
        }
        Ok(())
    })
    .context("regional scan")?;
    let failed = failures.load(Ordering::Relaxed);
    log::info!(
        "checked={count} failed={failed} added={} duration_ms={}",
        published.load(Ordering::Relaxed),
        started.elapsed().as_millis()
    );
    Ok((count, failed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{Reply, Server};
    use std::sync::{atomic::AtomicBool, Arc};
    #[test]
    fn localized_dates_and_unlinked_releases() {
        assert_eq!(normalize_date("9 de enero de 2024"), "2024-01-09");
        assert_eq!(normalize_date("11 déc. 2023"), "2023-12-11");
        assert_eq!(normalize_date("2025年2月3日"), "2025-02-03");
        let html = r#"<table class="gb-table"><tr><th>header</th></tr>
            <tr><td><a href="/123">iOS 27</a></td><td>iPhone</td><td>11 Dec 2026</td></tr>
            <tr><td>Safari 27<br>There are no published CVEs.</td><td>Mac</td><td>10 Dec 2026</td></tr></table>"#;
        let base = Url::parse("https://support.apple.com/en-us/100100").unwrap();
        let releases = parse_releases(html, &base).unwrap();
        assert_eq!(
            releases[0].url.as_deref(),
            Some("https://support.apple.com/123")
        );
        assert_eq!(releases[1].name, "Safari 27");
        assert!(releases[1].url.is_none());
    }

    #[test]
    fn check_catalog_recover_a_region_and_reuse_validators() {
        let failed = Arc::new(AtomicBool::new(true));
        let simulated = Arc::clone(&failed);
        let server = Server::spawn(move |req| {
            let regional = req.path.contains("/en-mt/");
            if regional && simulated.load(Ordering::Relaxed) {
                return Reply {
                    status: "200 OK",
                    headers: "",
                    body: "<h1>Temporary page</h1>".into(),
                };
            }
            if req.headers.contains("if-none-match: \"v1\"") {
                return Reply {
                    status: "304 Not Modified",
                    headers: "",
                    body: String::new(),
                };
            }
            Reply {status:"200 OK",headers:"ETag: \"v1\"\r\n",body:concat!(
                "<link rel=\"alternate\" hreflang=\"en-mt\" href=\"/en-mt/100100\">",
                "<table class=\"gb-table\"><tr><td>iOS 27</td><td>iPhone</td><td>12 Dec 2026</td></tr></table>"
            ).into()}
        });
        let dir = tempfile::tempdir().unwrap();
        let config = Config {
            database: dir.path().join("catalog.db"),
            token: None,
            admin: None,
            url: format!("{}/en-us/100100", server.url),
            seconds: 60,
            spread: 0,
        };
        db::initialize(&config.database).unwrap();
        assert_eq!(scan(&config, Selection::All, false).unwrap(), (2, 1));
        let conn = db::open(&config.database).unwrap();
        let status = db::statuses(&conn).unwrap();
        assert_eq!(status[0].locale, "en-mt");
        assert_eq!(status[0].outcome, "extraction");
        failed.store(false, Ordering::Relaxed);
        assert_eq!(scan(&config, Selection::Failed, true).unwrap(), (1, 0));
        assert_eq!(db::releases(&conn, "en-mt").unwrap().len(), 1);
        assert_eq!(scan(&config, Selection::All, false).unwrap(), (2, 0));
        assert!(db::statuses(&conn)
            .unwrap()
            .iter()
            .all(|status| status.failures == 0 && status.outcome == "not_modified"));
    }
}
