# CrazyOnes · Rust Docker deployment

The Compose project `crazyones-rust` runs a monitor and a Telegram bot with a common SQLite volume in `./data-rust`.

```sh
cp .env.example .env
# Set TELEGRAM_BOT_TOKEN and, optionally, ADMIN_USER_ID in .env.
docker compose up -d --build
docker compose logs -f
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Required by the bot | Telegram bot credentials |
| `ADMIN_USER_ID` | Empty | Telegram user ID for admin access and private alerts |
| `APPLE_UPDATES_URL` | Apple Support `en-us/100100` | Catalog discovery URL |
| `CRAZYONES_INTERVAL` | `21600` | Seconds between monitoring cycles |
| `CRAZYONES_SCAN_SPREAD_SECONDS` | `0` | Optional pacing of regional requests inside a cycle |
| `RUST_LOG` | `info` | Log level |

Use another token for a concurrent deployment. To reuse previous state, restore a consistent backup into `./data-rust/crazyones.db` before starting the containers. SQLite's database, WAL and shared-memory files must live on the same persistent volume.

To test only the monitor:

```sh
docker compose build monitor
docker compose run --rm monitor monitor --once
```
