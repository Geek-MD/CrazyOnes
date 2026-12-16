# CrazyOnes · Rust edition

CrazyOnes checks Apple's localized security releases and sends updates to Telegram subscribers. The monitor and bot run as separate processes backed by a shared SQLite database.

## Run the experimental build

Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN` and optionally `ADMIN_USER_ID`. Use a dedicated bot token for a parallel comparison so each deployment gets its own Telegram updates.

```sh
docker compose up -d --build
docker compose logs -f
```

This deployment uses the Compose project `crazyones-rust` and the data directory `./data-rust`. For more deployment options, see [Docker](DOCKER.md).

## Run the binary

Install a current stable Rust toolchain, then build and run the services from separate terminals:

```sh
cargo build --release --locked
./target/release/crazyones --version
./target/release/crazyones --database ./data-rust/crazyones.db monitor
./target/release/crazyones --database ./data-rust/crazyones.db bot
```

Use `monitor --once` for a single scan. The binary reads environment variables first and falls back to `config.json` for the Telegram token, catalog URL, and admin user ID. Use `--config <path>` to select a separate configuration file. See the [changelog](CHANGELOG.md) for version details.

## Telegram commands

- `/start` and `/stop` manage subscriptions.
- `/updates [tag]` shows up to ten releases for the selected locale, optionally filtered by product.
- `/language [code]` lists available locales or sets the language preference.
- `/about`, `/help`, and `/version [verbose]` show information about the bot.
- `/rebuild [failed|locale]` refreshes the catalog, failing locales, or one locale.
- `/stat [locales [code]]` shows process metrics or regional diagnostics in the administrator's private chat.
- `/subscribers` reports counts by chat type.
- `/hash [subscribers|name]` shows release hashes or delivery records.
- `/force updates` attempts pending delivery, and `/force <name|all> <hash>` sets a delivery marker.

The last five commands require the configured administrator. Start a private chat with the bot so it can send administrator alerts.

## Scraping and storage

The monitor reuses HTTP connections, checks up to four regions concurrently, and reuses conditional HTTP validators. Failed regions keep their last valid catalog. Temporary HTTP failures are retried, and the bot reports persistent regional failures to the administrator. Set `CRAZYONES_SCAN_SPREAD_SECONDS` to spread scheduled requests within the same cycle.

Release notifications use the normalized publication name and date. The monitor saves update tables and queued notifications together, and the bot records accepted deliveries in SQLite. Regional status and process metrics are also stored there. On Linux the bot monitors host pressure from the counters visible to its container. It alerts after three regular samples at 85% host CPU and 25% CrazyOnes CPU share, or at 15% available RAM or less.

To compare against an existing deployment, make a consistent backup of its SQLite database and use the copy at `./data-rust/crazyones.db`. This preserves existing subscriptions and delivery records for comparison. Use a separate test bot and database for delivery tests.

## Development

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
```
