# ruff: noqa: E501
"""SQLite persistence and one-time migration of CrazyOnes runtime JSON data."""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATABASE_FILE = Path(os.environ.get("CRAZYONES_DATABASE", "data/crazyones.db"))
SCHEMA_VERSION = 4

_RUNTIME_JSON = (
    "language_urls.json",
    "language_names.json",
    "updates_tracking.json",
    "subscriptions.json",
    "update_blocks.json",
    "bot_version.json",
    "new_updates_trigger.json",
    "new_updates_trigger.processing.json",
    "scraping_errors_trigger.json",
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        CREATE TABLE IF NOT EXISTS languages (
            code TEXT PRIMARY KEY,
            display_name TEXT,
            source_url TEXT NOT NULL,
            current_table_hash TEXT,
            last_checked_at TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS localized_updates (
            id INTEGER PRIMARY KEY,
            language_code TEXT NOT NULL REFERENCES languages(code) ON DELETE CASCADE,
            source_position INTEGER NOT NULL,
            name TEXT NOT NULL,
            target TEXT NOT NULL,
            release_date TEXT,
            info_url TEXT,
            signature TEXT NOT NULL,
            update_hash TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            is_current INTEGER NOT NULL DEFAULT 1 CHECK (is_current IN (0, 1)),
            UNIQUE(language_code, signature)
        );
        CREATE INDEX IF NOT EXISTS idx_updates_recent
            ON localized_updates(language_code, is_current, source_position);
        CREATE INDEX IF NOT EXISTS idx_updates_hash ON localized_updates(update_hash);
        CREATE TABLE IF NOT EXISTS scrape_validators (
            language_code TEXT PRIMARY KEY REFERENCES languages(code) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            etag TEXT,
            last_modified TEXT
        );

        CREATE TABLE IF NOT EXISTS subscriptions (
            chat_id TEXT PRIMARY KEY,
            language_code TEXT,
            active INTEGER NOT NULL DEFAULT 0,
            chat_username TEXT,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_subscriptions_active_language
            ON subscriptions(active, language_code);
        CREATE INDEX IF NOT EXISTS idx_subscriptions_username
            ON subscriptions(chat_username);

        CREATE TABLE IF NOT EXISTS update_blocks (
            id INTEGER PRIMARY KEY,
            language_code TEXT NOT NULL,
            block_hash TEXT NOT NULL,
            update_count INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(language_code, block_hash)
        );
        CREATE TABLE IF NOT EXISTS update_block_items (
            block_id INTEGER NOT NULL REFERENCES update_blocks(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            update_signature TEXT NOT NULL,
            PRIMARY KEY(block_id, position)
        );
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_pending ON jobs(job_type, status, id);
        CREATE TABLE IF NOT EXISTS scraping_errors (
            id INTEGER PRIMARY KEY,
            occurred_at TEXT NOT NULL,
            source TEXT NOT NULL,
            message TEXT NOT NULL,
            context_json TEXT NOT NULL,
            notified_at TEXT
        );
        CREATE TABLE IF NOT EXISTS resource_state (
            key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS scrape_status (
            language_code TEXT PRIMARY KEY REFERENCES languages(code) ON DELETE CASCADE,
            source_url TEXT NOT NULL,
            last_attempt_at TEXT NOT NULL,
            last_success_at TEXT,
            outcome TEXT NOT NULL,
            consecutive_failures INTEGER NOT NULL
        );
        PRAGMA user_version = 4;
        """
    )


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as file:
        return json.load(file)


def _signature(item: dict[str, Any]) -> str:
    return "|".join(
        str(item.get(key, "")).strip() for key in ("name", "target", "date", "url")
    )


def _update_hash(signature: str) -> str:
    import hashlib

    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def release_identity(name: Any, date: Any) -> str:
    """Identify a localized release independently of its position, link and target."""
    normalized = " ".join(unicodedata.normalize("NFKC", str(name)).split()).casefold()
    return json.dumps((normalized, str(date or "").strip()), ensure_ascii=False)


def release_identity_from_signature(signature: str) -> str:
    parts = signature.split("|", 3)
    return release_identity(parts[0], parts[2]) if len(parts) == 4 else ""


def _import_legacy(connection: sqlite3.Connection, data_dir: Path) -> None:
    now = utc_now()
    urls = _read_json(data_dir / "language_urls.json", {})
    names = _read_json(data_dir / "language_names.json", {})
    tracking = _read_json(data_dir / "updates_tracking.json", {})
    language_codes = set(urls) | set(names) | set(tracking)
    updates_dir = data_dir / "updates"
    if updates_dir.exists():
        language_codes.update(path.stem for path in updates_dir.glob("*.json"))
    for code in language_codes:
        state = tracking.get(code, {})
        connection.execute(
            "INSERT INTO languages(code, display_name, source_url, "
            "current_table_hash, updated_at) VALUES (?, ?, ?, ?, ?)",
            (
                code,
                names.get(code),
                urls.get(code, state.get("url", "")),
                state.get("hash"),
                now,
            ),
        )
    if updates_dir.exists():
        for path in sorted(updates_dir.glob("*.json")):
            for position, item in enumerate(_read_json(path, [])):
                signature = _signature(item)
                connection.execute(
                    "INSERT OR IGNORE INTO localized_updates(language_code, "
                    "source_position, name, target, release_date, info_url, signature, "
                    "update_hash, first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        path.stem,
                        position,
                        str(item.get("name", "")),
                        str(item.get("target", "")),
                        item.get("date"),
                        item.get("url"),
                        signature,
                        _update_hash(signature),
                        now,
                        now,
                    ),
                )
    save_subscriptions(_read_json(data_dir / "subscriptions.json", {}), connection)
    blocks = _read_json(data_dir / "update_blocks.json", {})
    for language_code, language_blocks in blocks.items():
        for block_hash, block in language_blocks.items():
            save_update_block(
                language_code,
                block_hash,
                block.get("update_signatures", []),
                connection,
            )
    for key, value in _read_json(data_dir / "bot_version.json", {}).items():
        set_app_state(key, str(value), connection)
    for filename in ("new_updates_trigger.processing.json", "new_updates_trigger.json"):
        trigger = _read_json(data_dir / filename, {})
        if trigger.get("updated_languages"):
            enqueue_job("updates", trigger, connection)
    errors = _read_json(data_dir / "scraping_errors_trigger.json", {}).get("errors", [])
    for error in errors:
        add_scraping_error(
            str(error.get("source", "unknown")),
            str(error.get("message", "")),
            error.get("context", {}),
            str(error.get("timestamp", now)),
            connection,
        )


def initialize_database(path: Path | str | None = None) -> Path:
    """Create the database, importing and then deleting obsolete JSON on first run."""
    database = Path(path) if path is not None else DATABASE_FILE
    if database.exists():
        with closing(_connect(database)) as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
                _create_schema(connection)
            elif connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                connection.execute("PRAGMA journal_mode = WAL")
        return database
    database.parent.mkdir(parents=True, exist_ok=True)
    temporary = database.with_suffix(database.suffix + ".migrating")
    temporary.unlink(missing_ok=True)
    try:
        with closing(_connect(temporary)) as connection:
            _create_schema(connection)
            with connection:
                _import_legacy(connection, database.parent)
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise RuntimeError(f"SQLite integrity check failed: {result}")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA journal_mode = DELETE")
        os.replace(temporary, database)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    for filename in _RUNTIME_JSON:
        (database.parent / filename).unlink(missing_ok=True)
    updates_dir = database.parent / "updates"
    if updates_dir.exists():
        for update_file in updates_dir.glob("*.json"):
            update_file.unlink()
        try:
            updates_dir.rmdir()
        except OSError:
            pass
    return initialize_database(database)


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    path = DATABASE_FILE
    if not path.exists():
        initialize_database(path)
    with closing(_connect(path)) as database_connection, database_connection:
        yield database_connection


def load_languages() -> dict[str, str]:
    with connection() as db:
        return {
            row["code"]: row["source_url"]
            for row in db.execute(
                "SELECT code, source_url FROM languages ORDER BY code"
            )
        }


def save_languages(languages: dict[str, str]) -> None:
    now = utc_now()
    with connection() as db, db:
        existing = set(languages)
        db.executemany(
            "INSERT INTO languages(code, source_url, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET source_url=excluded.source_url, "
            "updated_at=excluded.updated_at WHERE languages.source_url<>excluded.source_url",
            ((code, url, now) for code, url in languages.items()),
        )
        if existing:
            placeholders = ",".join("?" for _ in existing)
            db.execute(
                f"DELETE FROM languages WHERE code NOT IN ({placeholders})",
                tuple(existing),
            )


def load_tracking() -> dict[str, dict[str, str]]:
    with connection() as db:
        return {
            row["code"]: {"url": row["source_url"], "hash": row["current_table_hash"]}
            for row in db.execute(
                "SELECT code, source_url, current_table_hash FROM languages"
            )
            if row["current_table_hash"] is not None
        }


def save_tracking(tracking: dict[str, dict[str, str]]) -> None:
    now = utc_now()
    with connection() as db, db:
        for code, state in tracking.items():
            db.execute(
                "INSERT INTO languages(code, source_url, current_table_hash, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(code) DO UPDATE SET "
                "source_url=excluded.source_url, current_table_hash=excluded.current_table_hash, "
                "last_checked_at=excluded.updated_at, updated_at=excluded.updated_at",
                (code, state.get("url", ""), state.get("hash"), now),
            )


def save_updates(
    language_code: str,
    updates: list[dict[str, Any]],
    db: sqlite3.Connection | None = None,
) -> None:
    if db is None:
        with connection() as opened:
            save_updates(language_code, updates, opened)
        return
    now = utc_now()
    db.execute(
        "UPDATE localized_updates SET is_current=0 WHERE language_code=? AND is_current=1",
        (language_code,),
    )
    for position, item in enumerate(updates):
        signature = _signature(item)
        db.execute(
            "INSERT INTO localized_updates(language_code, source_position, name, target, "
            "release_date, info_url, signature, update_hash, first_seen_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(language_code, signature) "
            "DO UPDATE SET source_position=excluded.source_position, last_seen_at=excluded.last_seen_at, "
            "is_current=1",
            (
                language_code,
                position,
                str(item.get("name", "")),
                str(item.get("target", "")),
                item.get("date"),
                item.get("url"),
                signature,
                _update_hash(signature),
                now,
                now,
            ),
        )


def save_scraped_updates(
    language_code: str,
    source_url: str,
    table_hash: str,
    updates: list[dict[str, Any]],
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    force: bool = False,
    notify: bool = True,
) -> bool:
    """Commit a refreshed table and queue its notification together."""
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT source_url, current_table_hash FROM languages WHERE code=?",
            (language_code,),
        ).fetchone()
        if row is None or row["source_url"] != source_url:
            raise ValueError(
                f"Language URL changed during the scan for {language_code}"
            )
        previous_hash: str | None = row["current_table_hash"]
        changed = previous_hash != table_hash
        if changed or force:
            now = utc_now()
            additions: list[str] = []
            if changed and notify:
                known = {
                    release_identity(item["name"], item["release_date"])
                    for item in db.execute(
                        "SELECT DISTINCT name, release_date FROM localized_updates WHERE language_code=?",
                        (language_code,),
                    )
                }
                incoming = {
                    release_identity(item.get("name"), item.get("date"))
                    for item in updates
                }
                additions = sorted(incoming - known)
            save_updates(language_code, updates, db)
            db.execute(
                "UPDATE languages SET current_table_hash=?, last_checked_at=?, updated_at=? WHERE code=?",
                (table_hash, now, now, language_code),
            )
            if additions:
                enqueue_job(
                    "updates",
                    {
                        "updated_languages": [language_code],
                        "release_identities": additions,
                        "observed_at": now,
                    },
                    db,
                )
        if etag or last_modified:
            db.execute(
                "INSERT INTO scrape_validators(language_code, source_url, etag, last_modified) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(language_code) DO UPDATE SET "
                "source_url=excluded.source_url, etag=excluded.etag, last_modified=excluded.last_modified "
                "WHERE scrape_validators.source_url<>excluded.source_url OR "
                "scrape_validators.etag IS NOT excluded.etag OR "
                "scrape_validators.last_modified IS NOT excluded.last_modified",
                (language_code, source_url, etag, last_modified),
            )
        else:
            db.execute(
                "DELETE FROM scrape_validators WHERE language_code=?", (language_code,)
            )
        save_scrape_result(language_code, source_url, "ok", db=db)
        return changed


def save_scrape_result(
    code: str, url: str, outcome: str, *, db: sqlite3.Connection | None = None
) -> None:
    if db is None:
        with connection() as opened:
            save_scrape_result(code, url, outcome, db=opened)
        return
    now = utc_now()
    success = outcome in ("ok", "not_modified")
    db.execute(
        "INSERT INTO scrape_status(language_code, source_url, last_attempt_at, "
        "last_success_at, outcome, consecutive_failures) "
        "SELECT code, source_url, ?, ?, ?, ? FROM languages WHERE code=? AND source_url=? "
        "ON CONFLICT(language_code) DO UPDATE SET source_url=excluded.source_url, "
        "last_attempt_at=excluded.last_attempt_at, outcome=excluded.outcome, "
        "last_success_at=COALESCE(excluded.last_success_at, scrape_status.last_success_at), "
        "consecutive_failures=CASE WHEN excluded.consecutive_failures=0 THEN 0 "
        "WHEN excluded.source_url<>scrape_status.source_url THEN 1 "
        "ELSE scrape_status.consecutive_failures+1 END",
        (now, now if success else None, outcome, 0 if success else 1, code, url),
    )


def load_scrape_status() -> list[dict[str, Any]]:
    with connection() as db:
        rows = db.execute(
            "SELECT l.code, l.source_url, s.last_attempt_at, "
            "COALESCE(s.last_success_at, l.last_checked_at) AS last_success_at, "
            "s.outcome, COALESCE(s.consecutive_failures, 0) AS consecutive_failures "
            "FROM languages l LEFT JOIN scrape_status s ON s.language_code=l.code "
            "AND s.source_url=l.source_url ORDER BY consecutive_failures DESC, l.code"
        )
        return [dict(row) for row in rows]


def load_block_signatures(language: str, block_hash: str) -> list[str] | None:
    with connection() as db:
        rows = db.execute(
            "SELECT i.update_signature FROM update_blocks b LEFT JOIN update_block_items i "
            "ON i.block_id=b.id WHERE b.language_code=? AND b.block_hash=? ORDER BY i.position",
            (language, block_hash),
        ).fetchall()
        return [row[0] for row in rows if row[0] is not None] if rows else None


def load_scrape_validators() -> dict[str, tuple[str, dict[str, str]]]:
    with connection() as db:
        rows = db.execute(
            "SELECT language_code, source_url, etag, last_modified FROM scrape_validators"
        )
        return {
            row["language_code"]: (
                row["source_url"],
                {
                    header: row[column]
                    for header, column in (
                        ("If-None-Match", "etag"),
                        ("If-Modified-Since", "last_modified"),
                    )
                    if row[column]
                },
            )
            for row in rows
        }


def load_updates(
    language_code: str, db: sqlite3.Connection | None = None
) -> list[dict[str, Any]]:
    if db is None:
        with connection() as opened:
            return load_updates(language_code, opened)
    rows = db.execute(
        "SELECT source_position, name, target, release_date, info_url FROM "
        "localized_updates WHERE language_code=? AND is_current=1 "
        "ORDER BY source_position",
        (language_code,),
    )
    result = []
    for row in rows:
        item: dict[str, Any] = {
            "id": row["source_position"] + 1,
            "name": row["name"],
            "target": row["target"],
            "date": row["release_date"],
        }
        if row["info_url"]:
            item["url"] = row["info_url"]
        result.append(item)
    return result


def load_subscriptions(
    active_languages: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    query = "SELECT chat_id, payload_json FROM subscriptions"
    if active_languages is not None:
        if not active_languages:
            return {}
        placeholders = ",".join("?" for _ in active_languages)
        query += f" WHERE active=1 AND language_code IN ({placeholders})"
    with connection() as db:
        return {
            row["chat_id"]: json.loads(row["payload_json"])
            for row in db.execute(query + " ORDER BY chat_id", active_languages or [])
        }


def save_subscriptions(
    data: dict[str, dict[str, Any]], db: sqlite3.Connection | None = None
) -> None:
    def write(target: sqlite3.Connection) -> None:
        target.execute("DELETE FROM subscriptions")
        now = utc_now()
        target.executemany(
            "INSERT INTO subscriptions(chat_id, language_code, active, chat_username, "
            "payload_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    str(chat_id),
                    item.get("language_code"),
                    int(bool(item.get("active", False))),
                    item.get("chat_username"),
                    json.dumps(item, ensure_ascii=False),
                    now,
                )
                for chat_id, item in data.items()
            ],
        )

    if db is not None:
        write(db)
    else:
        with connection() as target, target:
            write(target)


def save_subscription(chat_id: str, item: dict[str, Any]) -> None:
    """Insert or update one subscription without rewriting unrelated subscribers."""
    with connection() as db:
        db.execute(
            "INSERT INTO subscriptions(chat_id, language_code, active, chat_username, "
            "payload_json, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET language_code=excluded.language_code, "
            "active=excluded.active, chat_username=excluded.chat_username, "
            "payload_json=excluded.payload_json, updated_at=excluded.updated_at",
            (
                chat_id,
                item.get("language_code"),
                int(bool(item.get("active", False))),
                item.get("chat_username"),
                json.dumps(item, ensure_ascii=False),
                utc_now(),
            ),
        )


def update_delivery_markers(
    db: sqlite3.Connection, chat_id: str, item: dict[str, Any], expected_payload: str
) -> None:
    db.execute(
        "UPDATE subscriptions SET payload_json=?, updated_at=? WHERE chat_id=? AND payload_json=?",
        (json.dumps(item, ensure_ascii=False), utc_now(), chat_id, expected_payload),
    )


def load_update_blocks() -> dict[str, dict[str, dict[str, Any]]]:
    result: dict[str, dict[str, dict[str, Any]]] = {}
    with connection() as db:
        rows = db.execute(
            "SELECT b.id, b.language_code, b.block_hash, b.update_count, "
            "i.update_signature FROM update_blocks b LEFT JOIN update_block_items i "
            "ON i.block_id=b.id ORDER BY b.id, i.position"
        )
        for row in rows:
            block = result.setdefault(row["language_code"], {}).setdefault(
                row["block_hash"],
                {"count": row["update_count"], "update_signatures": []},
            )
            if row["update_signature"] is not None:
                block["update_signatures"].append(row["update_signature"])
    return result


def save_update_block(
    language: str,
    block_hash: str,
    signatures: list[str],
    db: sqlite3.Connection | None = None,
) -> None:
    def write(target: sqlite3.Connection) -> None:
        inserted = target.execute(
            "INSERT OR IGNORE INTO update_blocks(language_code, block_hash, update_count, created_at) "
            "VALUES (?, ?, ?, ?)",
            (language, block_hash, len(signatures), utc_now()),
        )
        if inserted.rowcount == 0:
            return
        block_id = inserted.lastrowid
        target.executemany(
            "INSERT OR IGNORE INTO update_block_items(block_id, position, update_signature) "
            "VALUES (?, ?, ?)",
            [(block_id, i, value) for i, value in enumerate(signatures)],
        )

    if db is not None:
        write(db)
    else:
        with connection() as target, target:
            write(target)


def get_app_state() -> dict[str, str]:
    with connection() as db:
        return {
            row["key"]: row["value"]
            for row in db.execute("SELECT key, value FROM app_state")
        }


def load_resource_state() -> dict[str, dict[str, Any]]:
    with connection() as db:
        return {
            row["key"]: json.loads(row["payload_json"])
            for row in db.execute("SELECT key, payload_json FROM resource_state")
        }


def save_resource_state(key: str, payload: dict[str, Any]) -> None:
    with connection() as db:
        db.execute(
            "INSERT INTO resource_state(key, payload_json) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET payload_json=excluded.payload_json",
            (key, json.dumps(payload)),
        )


def set_app_state(key: str, value: str, db: sqlite3.Connection | None = None) -> None:
    target = db
    if target is not None:
        target.execute(
            "INSERT INTO app_state(key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) "
            "DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, utc_now()),
        )
    else:
        with connection() as opened, opened:
            set_app_state(key, value, opened)


def enqueue_job(
    job_type: str, payload: dict[str, Any], db: sqlite3.Connection | None = None
) -> None:
    if db is not None:
        db.execute(
            "INSERT INTO jobs(job_type, status, payload_json, created_at) VALUES (?, 'pending', ?, ?)",
            (job_type, json.dumps(payload, ensure_ascii=False), utc_now()),
        )
    else:
        with connection() as opened, opened:
            enqueue_job(job_type, payload, opened)


def claim_jobs(
    job_type: str, db: sqlite3.Connection | None = None
) -> tuple[list[int], list[dict[str, Any]]]:
    if db is None:
        with connection() as opened:
            opened.execute("BEGIN IMMEDIATE")
            return claim_jobs(job_type, opened)
    rows = db.execute(
        "SELECT id, payload_json FROM jobs WHERE job_type=? AND status='pending' ORDER BY id",
        (job_type,),
    ).fetchall()
    ids = [row["id"] for row in rows]
    if ids:
        db.executemany(
            "UPDATE jobs SET status='processing' WHERE id=?", [(item,) for item in ids]
        )
    return ids, [json.loads(row["payload_json"]) for row in rows]


def claim_update_batch() -> tuple[
    list[int], list[dict[str, Any]], dict[str, list[dict[str, Any]]]
]:
    """Freeze the catalog alongside its jobs before releasing the write lock."""
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        ids, payloads = claim_jobs("updates", db)
        codes = {
            str(code)
            for payload in payloads
            for code in payload.get("updated_languages", [])
        }
        snapshot = {
            code: load_updates(code, db)
            for code in codes
            if db.execute(
                "SELECT 1 FROM subscriptions WHERE active=1 AND language_code=? LIMIT 1",
                (code,),
            ).fetchone()
        }
        return ids, payloads, snapshot


def requeue_interrupted_jobs(job_type: str) -> None:
    with connection() as db:
        db.execute(
            "UPDATE jobs SET status='pending' WHERE job_type=? AND status='processing'",
            (job_type,),
        )


def finish_jobs(ids: list[int], success: bool) -> None:
    if not ids:
        return
    with connection() as db, db:
        if success:
            db.executemany("DELETE FROM jobs WHERE id=?", [(item,) for item in ids])
        else:
            db.executemany(
                "UPDATE jobs SET status='pending' WHERE id=?", [(item,) for item in ids]
            )


def add_scraping_error(
    source: str,
    message: str,
    context: dict[str, Any],
    occurred_at: str | None = None,
    db: sqlite3.Connection | None = None,
) -> None:
    if db is not None:
        db.execute(
            "INSERT INTO scraping_errors(occurred_at, source, message, context_json) VALUES (?, ?, ?, ?)",
            (
                occurred_at or utc_now(),
                source,
                message,
                json.dumps(context, ensure_ascii=False),
            ),
        )
    else:
        with connection() as opened, opened:
            add_scraping_error(source, message, context, occurred_at, opened)


def load_pending_scraping_errors() -> list[dict[str, Any]]:
    with connection() as db:
        rows = db.execute(
            "SELECT id, occurred_at, source, message, context_json FROM scraping_errors "
            "WHERE notified_at IS NULL ORDER BY id LIMIT 10"
        ).fetchall()
    return [
        {
            "id": row["id"],
            "timestamp": row["occurred_at"],
            "source": row["source"],
            "message": row["message"],
            "context": json.loads(row["context_json"]),
        }
        for row in rows
    ]


def acknowledge_scraping_errors(ids: list[int]) -> None:
    now = utc_now()
    with connection() as db:
        db.executemany(
            "UPDATE scraping_errors SET notified_at=? WHERE id=?",
            ((now, error_id) for error_id in ids),
        )
