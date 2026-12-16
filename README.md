# CrazyOnes

![Version](https://img.shields.io/github/v/release/Geek-MD/CrazyOnes?label=version)
![Python Version](https://img.shields.io/badge/python-3.10%2B-blue)
![Code Style: Ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)
![Type Checked: mypy](https://img.shields.io/badge/type%20checked-mypy-blue)
![License](https://img.shields.io/badge/license-MIT-green)

**CrazyOnes** is a Python-based service designed to automate monitoring and notifications about Apple security updates.

The system continuously monitors Apple's security updates page across all available languages, detecting new updates and tracking changes automatically. It consists of two independent services that work together:

1. **Monitoring Service** - Runs every 6 hours to scrape and detect new updates
2. **Bot Service** - Runs continuously to handle user commands and send notifications

## Key Features

- 🔄 **Dual-service architecture** - Monitoring and bot run as independent systemd services
- 🔔 **Smart notifications** - Users receive only new updates they haven't seen before
- 🌍 **Multi-language support** - monitors all language versions of Apple Updates
- 🔍 **Smart change detection** - uses HTTP validators when available and hashes
  the extracted table to detect changes
- 📊 **Integrated workflow**:
  1. Monitoring service scrapes Apple Updates and detects changes
  2. Saves changes and queues notification jobs in SQLite
  3. Bot service delivers queued notifications to active subscribers in affected locales
  4. Tracks sent updates per user to avoid duplicates
- 🔐 **Token validation** ensures Telegram bot token is properly configured
- 🐳 **Docker-ready deployment** with `Dockerfile` and `compose.yaml`
- 💾 **Persistent data** stored transactionally in SQLite
- ⚙️ **Easy setup** with configuration wizard and systemd service support
- 🥧 **Raspberry Pi compatible** - perfect for running on Raspberry Pi devices

## Architecture

- **crazyones.service** - Monitoring service that scrapes Apple Updates every 6 hours
- **crazyones-bot.service** - Telegram bot service that runs continuously

Both services run independently and share `data/crazyones.db`. The monitor
commits newly scraped updates and notification jobs in the same transaction.
The bot polls SQLite for pending work and records each successful delivery.

## Usage

### Quick Start

After installation, the simplest way to start using CrazyOnes is:

```bash
# Run the configuration wizard (first time setup)
python crazyones.py

# Or manually specify token and run once
python crazyones.py --token YOUR_BOT_TOKEN

# Run in daemon mode (continuous monitoring)
python crazyones.py --token YOUR_BOT_TOKEN --daemon
```

### Running as a Service (Recommended)

**v1.0.0 introduces a dual-service architecture** that runs the monitoring and bot as separate systemd services. This is the recommended way to run CrazyOnes in production.

The configuration wizard will install both services:

```bash
# Run the configuration wizard
python crazyones.py
# or
python crazyones.py --config
```

Once installed, you have two services:

```bash
# Monitoring service (checks for updates every 6 hours)
sudo systemctl status crazyones          # Check status
sudo systemctl stop crazyones            # Stop service
sudo systemctl restart crazyones         # Restart service
sudo journalctl -u crazyones -f          # View logs

# Bot service (runs continuously)
sudo systemctl status crazyones-bot      # Check status
sudo systemctl stop crazyones-bot        # Stop service
sudo systemctl restart crazyones-bot     # Restart service
sudo journalctl -u crazyones-bot -f      # View logs
```

Both services will:
- Start automatically on system boot
- Restart automatically if they crash
- Run independently without blocking each other

### Docker Installation (v1.1.0)

CrazyOnes v1.1.0 adds container support with Docker and Docker Compose.

#### 1) Prepare environment variables

```bash
cp .env.example .env
```

Open `.env` and replace the token:

```env
TELEGRAM_BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrsTUVwxyz-1234567890
APPLE_UPDATES_URL=https://support.apple.com/en-us/100100
CRAZYONES_INTERVAL=21600
```

> ⚠️ Important: If `TELEGRAM_BOT_TOKEN` keeps the example value, container startup stops automatically and shows the error in terminal output and in `crazyones.log`.

#### 2) Build and run

```bash
docker compose up --build -d
```

This starts two containers:
- `crazyones-monitor` (daemon monitoring cycle)
- `crazyones-bot` (Telegram bot service)

#### 3) View logs

```bash
docker compose logs -f crazyones-monitor
docker compose logs -f crazyones-bot
```

#### 4) Stop

```bash
docker compose down
```

### Daemon Mode (Manual Running)

You can also run the monitoring service manually in daemon mode:

```bash
# Run as daemon with default 6-hour interval (4x per day)
python crazyones.py --token YOUR_BOT_TOKEN --daemon

# Run as daemon with custom interval (e.g., every 3 hours)
python crazyones.py --token YOUR_BOT_TOKEN --daemon --interval 10800

# Run as daemon with custom URL
python crazyones.py --token YOUR_BOT_TOKEN --url https://support.apple.com/es-es/100100 --daemon
```

**Note:** In v1.0.0, the bot runs as a separate service. To run the bot manually, use:

```bash
# Run bot service manually (requires config.json with token)
python -m scripts.bot_service
```

### How It Works

The monitoring and notification system works as follows:

1. **Monitoring service** scrapes language URLs from Apple Updates page
2. **Monitoring service** detects security updates from each language URL, including rows without detail links
3. If new updates are found, enqueues a durable notification job in SQLite
4. **Bot service** checks for pending SQLite jobs every 30 seconds
5. **Bot service** claims each job and sends notifications to subscribers
6. Compares per-language SHA-256 update-block hashes and only sends entries absent
   from each subscriber's previous block
7. Records every successfully notified block and its content-addressed details in
   `data/crazyones.db`
8. Users can also manually request latest updates using `/updates` command

#### Scraping failures and retries

The monitor reuses HTTP connections and checks up to four locales concurrently.
When Apple provides `ETag` or `Last-Modified`, the monitor uses them on subsequent
requests and skips parsing when Apple returns `304 Not Modified`.

A `400 Bad Request` is retried once for any locale. Temporary connection errors,
timeouts, HTTP `408`, `429`, and `5xx` responses use bounded retries with backoff.
If a locale still fails, the monitor keeps its last valid updates, checks the
remaining locales, and retries it on the next scheduled scan. If language
discovery fails, the monitor uses its saved catalog. With an administrator
configured, scraping alerts stay pending until Telegram accepts them.

The scan summary reports duration, download attempts, cached pages, failed
locales, and peak process memory on Linux and macOS. Debug logging adds
separate download and parse times.

**Telegram Bot Features:**
- Users can subscribe by sending `/start` to the bot and immediately receive the
  10 most recent updates; that initial delivery is recorded as their baseline
- Select their preferred Apple Updates language
- **Automatic UI language detection** - bot interface adapts to user's selected language
- **158 languages supported** - full translation system with JSON-based string management; all locale files are translated into their respective native languages
- **Base-language locale fallback** - regional locales (for example, `es-cl`) can reuse complete base translations (such as `es-es`) when a key is missing
- **Two ways to receive updates:**
  1. **Automatic notifications** - Receive new updates as they're detected (only unseen updates)
  2. **Manual request** - Use `/updates` command to get the latest 10 updates anytime
- Notifications are formatted in the user's selected language
- Users can unsubscribe anytime by sending `/stop`
- Automatically unsubscribes when bot is removed from channels/groups
- **Update tracking** - System remembers which updates were sent to each user to avoid duplicates

**Supported Languages:**
The bot supports 158 languages with automatic interface translation:
- **English variants**: en-us, en-gb, en-au, en-ca, en-in, and 50+ more
- **Spanish variants**: es-es, es-mx, es-ar, es-cl, and 15+ more
- **French variants**: fr-fr, fr-ca, fr-be, fr-ch, and 10+ more
- **Arabic variants**: ar-ae, ar-sa, ar-eg, and 10+ more
- **Chinese variants**: zh-cn, zh-tw, zh-hk, zh-sg, zh-mo
- **German, Italian, Japanese, Korean, Portuguese, Russian**, and many more

When a user selects their Apple Updates language preference, the bot automatically:
- Displays all messages in that language (all 158 locales have native translations)
- Fallback to English for any missing keys in partially-translated locales
- Maintains consistent user experience across all commands

**Bot Commands:**
- `/start` - Subscribe to Apple Updates notifications and select language
- `/stop` - Unsubscribe and stop receiving notifications
- `/updates` - Show last 10 updates in your subscribed language
- `/updates [tag]` - Show last 10 updates filtered by tag (e.g., `/updates ios`)
- `/language` - List all available languages
- `/language [code]` - Show updates for a specific language (e.g., `/language en-us`)
- `/about` - Information about this bot
- `/help` - Show all available commands and usage information
- `/version` - Show the currently running bot version

**Administrator Commands** (visible only to the configured admin):
- `/rebuild` - Force a full refresh of Apple security updates for all available locales
- `/stat` - Show monitor and bot CPU and memory in a private chat with the administrator
- `/stat locales [locale]` - Show failing regions or the latest results for a region
- `/rebuild failed` or `/rebuild <locale>` - Retry failing regions or refresh one region
- `/subscribers` - Show total active subscriber count broken down by individual users, channels, and groups
- `/hash` - Show the 10 latest updates with each update's SHA-256 hash
- `/hash subscribers` - List active subscribers and the hash of the latest update delivered to each one
- `/hash [username]` - Show a user, channel, or group and the hash of its latest delivered update (also accepts a chat ID)
- `/force updates` - Immediately deliver every pending update to active subscribers, updating each successful recipient's notification hash so later automatic notifications continue from the new baseline
- `/force [username|all] [hash]` - Register an update hash as the latest update received by one active user, group, or channel, or by all active subscribers

Successful deliveries persist the individual update hash, signature, and delivery time. New subscriptions also store their subscription time. For records created by older versions, `/hash` recovers and stores the latest hash from the available notification-block or legacy marker data; if none exists, it reports that the delivery cannot be verified instead of guessing.

**Fuzzy Matching (Smart Suggestions):**
The bot includes intelligent fuzzy matching to help users when they make typos:

- **Command suggestions**: If you type an invalid command, the bot suggests the correct one
  - Example: `/languages` → "Did you mean `/language`?"
  - Example: `/updat` → "Did you mean `/updates`?"
  - Example: `/halp` → "Did you mean `/help`?"

- **Tag suggestions**: When filtering updates by tag, typos are automatically matched to valid OS names
  - Example: `/updates mangos` → suggests "macos"
  - Example: `/updates visinos` → suggests "visionos"
  - Example: `/updates ioss` → suggests "ios"
  - Uses word-boundary regex to extract OS names (iOS, macOS, visionOS, watchOS, tvOS, iPadOS) from update names

Press `Ctrl+C` to stop the daemon gracefully.

#### One-Time Execution

For a single monitoring cycle without daemon mode:

```bash
# Single execution with token (uses URL from config.json)
python crazyones.py --token YOUR_BOT_TOKEN

# Single execution with specific URL
python crazyones.py --token YOUR_BOT_TOKEN --url https://support.apple.com/es-es/100100

# Short form
python crazyones.py -t YOUR_BOT_TOKEN -u https://support.apple.com/fr-fr/100100

# Show version
python crazyones.py --version

# Show help
python crazyones.py --help
```

The one-time execution will:
1. Validate the Telegram bot token
2. Save the token and URL to config.json for future use
3. Scrape the Apple Updates page for language-specific URLs (with smart merging)
4. Monitor security updates from each language URL
5. Generate/update language names based on discovered URLs
6. Log all activity to crazyones.log (automatically rotated to keep 1000 most recent lines)
7. Exit after completing the cycle

**Note**: For production use, especially on Raspberry Pi or servers, it's recommended to use daemon mode or the systemd service instead of running individual scripts.

### Regional change detection (v2.2.0)

CrazyOnes identifies an Apple publication within each locale by normalized
release name and date. Reordering rows or editing a release link or device list
refreshes the catalog without sending a new-release notification. A newly
observed publication can be announced even when Apple inserts it lower in the
table. A change to the name or date may be treated as a new publication.

Use `/stat locales` in the administrator's private chat to see failing regions
and `/stat locales en-mt` to inspect a single locale. Results include the last
attempt, last successful check, failure type, and consecutive failures.
`/rebuild failed` retries only regions that failed their last check.
Manual refreshes queue notifications for newly discovered releases.
Existing SQLite databases gain the regional status table automatically at startup.

Set `CRAZYONES_SCAN_SPREAD_SECONDS` to an integer from `0` to `600` to spread the
start of regional downloads within a scheduled scan. The default is `0`. For
example, `120` spaces out the regional requests across roughly two minutes while
still checking each region once per cycle. Slow requests can extend the cycle.
The pause between starts is capped at five seconds so small catalogs finish sooner.

### Resource usage and alerts

The monitor and bot record resource samples in the service logs every 60 seconds
and at phase transitions. Both services share the latest snapshots in SQLite.
Use `/stat` in the administrator's private Telegram chat to see current or last
known resident memory (RSS), the sampled peak for each recent phase, and the
process RSS peak since startup. A phase CPU value of 100% equals one fully busy
logical core. Host CPU and the CrazyOnes share use the capacity of all visible
logical cores.

On Linux the bot sends a private alert after three consecutive regular samples
meet either condition. Set `ADMIN_USER_ID` in Docker or `admin_user_id` in
`config.json` to your Telegram user ID, and start a private chat with the bot so
it can reach you.

- Total host CPU is at least 85% and CrazyOnes accounts for at least 25% of total
  host CPU capacity.
- Available host RAM is 15% or less. Other containers can contribute to this alert.

The bot sends one alert per pressure episode, with at least 30 minutes between
alerts of the same kind. Host CPU, available RAM, and current RSS rely on Linux
`/proc` readings. Unsupported or unavailable metrics appear as `—`. These figures
describe the host as visible to the containers, without requiring a Docker socket.

### SQLite storage and automatic migration

Runtime state is stored in `data/crazyones.db`. On the first execution, if that
database does not exist, CrazyOnes automatically imports the legacy runtime JSON
files into a temporary SQLite database, validates it with `PRAGMA integrity_check`,
publishes it atomically, and only then removes the migrated files. If parsing,
importing, or validation fails, the JSON sources are retained and no partial
database is published.

The migration includes language URLs and names, scrape hashes, localized updates,
subscriptions, notification blocks, pending triggers, scraping errors, and bot
version state. `config.json` and `scripts/translations/*.json` remain JSON because
they are configuration and version-controlled translation resources rather than
runtime state. Set `CRAZYONES_DATABASE` to use a database path other than
`data/crazyones.db`.

SQLite uses foreign keys, WAL journaling, a busy timeout, and indexed language,
subscription, update-hash, and pending-job lookups. Keep the `data` directory on
persistent storage when running in Docker.

Version 2.0.3 upgrades existing SQLite databases automatically at startup to store
HTTP validators for localized pages.

### Configuration

The `config.json` file stores your Telegram bot token and default Apple Updates URL:

```json
{
  "version": "X.Y.Z",
  "apple_updates_url": "https://support.apple.com/en-us/100100",
  "telegram_bot_token": "YOUR_TELEGRAM_BOT_TOKEN_HERE"
}
```

This file is automatically created/updated when you run:
- The configuration wizard: `python crazyones.py --config`
- crazyones.py with the `--token` and `--url` parameters

The configuration persists across runs, so you only need to set it up once.

### Advanced: Individual Scripts (Development Only)

**Note**: The individual scripts are now integrated into the main workflow when using `crazyones.py` with or without `--daemon`.

**Quick Summary of Execution Order:**
1. **First**: `scrape_apple_updates.py` - Downloads language URLs from Apple
2. **Second**: `monitor_apple_updates.py` - Scrapes security updates for each language
3. **Optional**: `generate_language_names.py` - Auto-run by scrape script

These commands are primarily for development and testing purposes.

### Testing

To test the scraper logic without making actual HTTP requests:

```bash
# Test language URL extraction
python -m tests.test_scraper

# Test with actual Apple HTML structure
python -m tests.test_actual_html

# Test the monitoring and scraping module
python -m tests.test_monitor
```

## Code Quality

This project follows strict code quality standards:

- **Linting**: [Ruff](https://docs.astral.sh/ruff/) for fast Python linting
- **Type Checking**: [mypy](https://mypy-lang.org/) with strict mode enabled
- **Formatting**: Ruff formatter for consistent code style

To check code quality:

```bash
# Run linter
ruff check scripts/*.py tests/*.py

# Run type checker
mypy scripts/*.py --strict

# Auto-format code
ruff format scripts/*.py tests/*.py
```

## Releasing a New Version

`pyproject.toml` is the **single source of truth** for the version number. To release a new version:

1. Update `version` in `pyproject.toml` (e.g. `version = "1.3.0"`).
2. Commit and tag the release (e.g. `git tag v1.3.0`).
3. Run the **Build and Publish Docker Image** workflow — it reads the version directly from `pyproject.toml`.

The `/version` Telegram command and the `--version` CLI flag both resolve the version at runtime from the installed package metadata, which is derived from `pyproject.toml`. No other files need to be updated.
