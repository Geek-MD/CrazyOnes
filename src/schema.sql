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
