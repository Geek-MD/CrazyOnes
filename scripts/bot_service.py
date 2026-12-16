#!/usr/bin/env python3
"""
Telegram bot service that runs independently as a systemd service.

This service runs the Telegram bot in standalone mode, separate from the
monitoring/scraping service. It receives notifications about new updates
through a trigger file mechanism and sends them to subscribers.
"""

import asyncio
import json
import logging
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram.ext import Application

try:
    from . import database, resource_monitor
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]
    import resource_monitor  # type: ignore[import-not-found,no-redef]

# Type alias for Application with all-Any type args (6 required by python-telegram-bot)
AnyApplication = Application[Any, Any, Any, Any, Any, Any]

try:
    # Try relative import (when used as a module)
    from .generate_language_names import LANGUAGE_NAME_MAP
    from .telegram_bot import (
        build_update_hash,
        build_update_signature,
        create_application,
        format_resource_alert,
        format_update_line_markdown,
        get_translation,
        get_user_language,
        legacy_markdown_to_commonmark,
        load_admin_user_id,
        load_bot_version,
        load_config_version,
        load_subscriptions,
        load_updates_for_language,
        register_update_block,
        render_telegram_markdown,
        save_bot_version,
        save_delivery_state,
        send_version_notifications,
    )
except ImportError:
    # Fall back to absolute import (when run directly)
    from generate_language_names import (  # type: ignore[import-not-found,no-redef]
        LANGUAGE_NAME_MAP,
    )
    from telegram_bot import (  # type: ignore[import-not-found,no-redef]
        build_update_hash,
        build_update_signature,
        create_application,
        format_resource_alert,
        format_update_line_markdown,
        get_translation,
        get_user_language,
        legacy_markdown_to_commonmark,
        load_admin_user_id,
        load_bot_version,
        load_config_version,
        load_subscriptions,
        load_updates_for_language,
        register_update_block,
        render_telegram_markdown,
        save_bot_version,
        save_delivery_state,
        send_version_notifications,
    )

# Setup logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)

logger = logging.getLogger(__name__)

# Trigger file for new updates
TRIGGER_FILE = "data/new_updates_trigger.json"
PROCESSING_TRIGGER_FILE = "data/new_updates_trigger.processing.json"
SCRAPING_ERROR_TRIGGER_FILE = "data/scraping_errors_trigger.json"

# Shutdown event
_shutdown_event = asyncio.Event()
_delivery_lock = asyncio.Lock()


@dataclass
class DeliveryReport:
    """Outcome counters for one serialized notification run."""

    notified: int = 0
    up_to_date: int = 0
    recovered: int = 0
    failed: int = 0
    skipped: int = 0

    @property
    def completed(self) -> bool:
        return self.failed == 0


@dataclass
class QueuedReleases:
    identities: set[str] = field(default_factory=set)
    oldest_observation: str | None = None
    includes_legacy_job: bool = False


async def check_for_scraping_errors(application: AnyApplication) -> None:
    """Check for scraping error triggers and notify the configured admin user."""
    if SCRAPING_ERROR_TRIGGER_FILE == "data/scraping_errors_trigger.json":
        errors = await asyncio.to_thread(database.load_pending_scraping_errors)
        if errors and await send_scraping_error_notification(application, errors):
            await asyncio.to_thread(
                database.acknowledge_scraping_errors, [error["id"] for error in errors]
            )
        return
    trigger_path = Path(SCRAPING_ERROR_TRIGGER_FILE)

    if not trigger_path.exists():
        return

    logger.info("Scraping error trigger detected, notifying administrator...")

    try:
        with open(trigger_path, encoding="utf-8") as f:
            trigger_data: dict[str, Any] = json.load(f)

        errors = trigger_data.get("errors", [])
        if not isinstance(errors, list) or not errors:
            logger.warning("Scraping error trigger file had no errors")
            trigger_path.unlink()
            return

        if await send_scraping_error_notification(application, errors):
            trigger_path.unlink()

    except Exception as e:
        logger.error(f"Error processing scraping error trigger file: {e}")


async def send_scraping_error_notification(
    application: AnyApplication, errors: list[Any]
) -> bool:
    """Send scraping failure details to the configured administrator."""
    admin_user_id = load_admin_user_id()

    if not admin_user_id:
        logger.warning("Scraping error detected, but admin_user_id is not configured")
        return False

    formatted_errors = []
    for idx, error in enumerate(errors[:10], 1):
        if not isinstance(error, dict):
            formatted_errors.append(f"{idx}. {error}"[:360])
            continue

        source = error.get("source", "unknown")
        timestamp = error.get("timestamp", "unknown time")
        message = str(error.get("message", "Unknown scraping error"))
        context = error.get("context", {})
        context_text = ""
        if isinstance(context, dict) and context:
            context_text = "\n   Context: " + ", ".join(
                f"{key}={value}" for key, value in context.items()
            )

        formatted_errors.append(
            (
                f"{idx}. Source: {source}\n"
                f"   Time: {timestamp}\n"
                f"   Error: {message[:160]}"
                f"{context_text}"
            )[:360]
        )

    omitted_count = len(errors) - len(formatted_errors)
    omitted_text = (
        f"\n\n...and {omitted_count} more error(s)." if omitted_count > 0 else ""
    )

    message = (
        "🚨 CrazyOnes scraping error\n\n"
        "The Apple Updates web scraping process reported a problem:\n\n"
        + "\n\n".join(formatted_errors)
        + omitted_text
    )

    await application.bot.send_message(chat_id=int(admin_user_id), text=message)
    logger.info(f"Sent scraping error notification to admin {admin_user_id}")
    return True


def signal_handler(signum: int, frame: object) -> None:
    """Handle shutdown signals gracefully."""
    logger.info("Shutdown signal received")
    _shutdown_event.set()


async def check_for_new_updates(application: AnyApplication) -> None:
    """
    Check for new updates trigger file and notify subscribers.

    This function checks for a trigger file that is created by the monitoring
    service when new updates are detected. It then sends notifications to
    subscribers for updates they haven't received yet.

    Args:
        application: The Telegram application instance
    """
    if (
        TRIGGER_FILE == "data/new_updates_trigger.json"
        and PROCESSING_TRIGGER_FILE == "data/new_updates_trigger.processing.json"
    ):
        async with _delivery_lock:
            await deliver_update_batch(application)
        return

    trigger_path = Path(TRIGGER_FILE)
    processing_path = Path(PROCESSING_TRIGGER_FILE)

    if not processing_path.exists() and not trigger_path.exists():
        return

    logger.info("New updates trigger detected, processing notifications...")

    try:
        # Atomically claim new work. A processing file left by a crash is retried.
        if not processing_path.exists():
            trigger_path.replace(processing_path)

        with open(processing_path, encoding="utf-8") as f:
            trigger_data: dict[str, Any] = json.load(f)

        # Get updated languages
        updated_languages = trigger_data.get("updated_languages", [])

        if not updated_languages:
            logger.warning("Trigger file had no updated languages")
            processing_path.unlink()
            return

        logger.info(f"Processing updates for {len(updated_languages)} languages")

        # Send notifications to subscribers
        completed = await send_new_updates_to_subscribers(
            application, updated_languages
        )
        if completed:
            processing_path.unlink()
        else:
            logger.warning("Some notifications failed; trigger retained for retry")

    except Exception as e:
        logger.error(f"Error processing trigger file: {e}")
        logger.warning("Trigger retained for retry")


async def deliver_update_batch(application: AnyApplication) -> None:
    job_ids, payloads, snapshot = await asyncio.to_thread(database.claim_update_batch)
    if not job_ids:
        return
    completed = False
    try:
        releases_by_language: dict[str, QueuedReleases] = {}
        for payload in payloads:
            identities = payload.get("release_identities")
            observed_at = str(payload.get("observed_at", ""))
            for language in payload.get("updated_languages", []):
                batch = releases_by_language.setdefault(str(language), QueuedReleases())
                if isinstance(identities, list):
                    batch.identities.update(identities)
                    if (
                        batch.oldest_observation is None
                        or observed_at < batch.oldest_observation
                    ):
                        batch.oldest_observation = observed_at
                else:
                    batch.includes_legacy_job = True
        if not snapshot:
            completed = True
            return
        with resource_monitor.BOT.phase("sending"):
            report = await _send_new_updates_to_subscribers(
                application,
                sorted(snapshot),
                releases_by_language=releases_by_language,
                catalog_snapshot=snapshot,
            )
        completed = report.completed
    finally:
        await asyncio.to_thread(database.finish_jobs, job_ids, completed)


async def send_new_updates_to_subscribers(
    application: AnyApplication,
    updated_languages: list[str],
    *,
    use_confirmed_delivery_marker: bool = False,
) -> bool:
    """Serialize notification runs so confirmed delivery state cannot be overwritten."""
    async with _delivery_lock:
        with resource_monitor.BOT.phase("sending"):
            report = await _send_new_updates_to_subscribers(
                application,
                updated_languages,
                use_confirmed_delivery_marker=use_confirmed_delivery_marker,
            )
        return report.completed


async def force_pending_updates_to_subscribers(
    application: AnyApplication, updated_languages: list[str]
) -> DeliveryReport:
    """Force pending deliveries and recover subscribers with orphaned markers."""
    async with _delivery_lock:
        with resource_monitor.BOT.phase("sending"):
            return await _send_new_updates_to_subscribers(
                application,
                updated_languages,
                use_confirmed_delivery_marker=True,
                recover_orphaned_markers=True,
            )


async def _send_new_updates_to_subscribers(
    application: AnyApplication,
    updated_languages: list[str],
    *,
    use_confirmed_delivery_marker: bool = False,
    recover_orphaned_markers: bool = False,
    releases_by_language: dict[str, QueuedReleases] | None = None,
    catalog_snapshot: dict[str, list[dict[str, Any]]] | None = None,
) -> DeliveryReport:
    """
    Send new updates to subscribers for the specified languages.

    Args:
        application: The Telegram application instance
        updated_languages: List of language codes that have new updates
    """
    started = time.monotonic()
    active_languages = set(updated_languages)
    subscriptions = await asyncio.to_thread(
        load_subscriptions, sorted(active_languages)
    )
    updates_by_language: dict[str, list[dict[str, Any]]] = catalog_snapshot or {}
    block_by_language: dict[str, str] = {}
    known_blocks: dict[tuple[str, str], set[str] | None] = {}
    report = DeliveryReport()

    if not subscriptions:
        logger.info("No subscriptions found")
        return report

    notification_count = 0
    subscriptions_changed = False

    for chat_id, subscription_data in subscriptions.items():
        if not subscription_data.get("active", False):
            continue

        language_code = subscription_data.get("language_code")
        if not language_code or language_code not in active_languages:
            continue

        if language_code not in updates_by_language:
            updates_by_language[language_code] = await asyncio.to_thread(
                load_updates_for_language, language_code
            )
        updates = updates_by_language[language_code]

        if not updates:
            report.skipped += 1
            continue

        new_updates: list[dict[str, Any]]
        latest_signature: str | None
        marker_found = True
        if use_confirmed_delivery_marker:
            last_update_signature = get_confirmed_delivery_signature(
                subscription_data, updates
            )
            (
                new_updates,
                latest_signature,
                marker_found,
            ) = get_new_updates_since_signature(updates, last_update_signature)

            if recover_orphaned_markers and (
                not last_update_signature or not marker_found
            ):
                # A forced administrative recovery must not silently treat an
                # unknown confirmed marker as success. Re-send a bounded recent
                # block so the subscriber reaches a verifiable current baseline.
                new_updates = updates[:10]
                report.recovered += 1
                logger.warning(
                    "Recovering orphaned delivery marker for chat %s (lang: %s)",
                    chat_id,
                    language_code,
                )
        else:
            last_update_signature = get_last_update_signature(
                subscription_data, updates
            )
            (
                new_updates,
                latest_signature,
                marker_found,
            ) = get_new_updates_since_signature(updates, last_update_signature)

        queued = (releases_by_language or {}).get(language_code)
        if queued is not None and queued.identities:
            new_updates = await select_queued_releases(
                language_code,
                subscription_data,
                updates,
                new_updates,
                queued,
                known_blocks,
            )

        if latest_signature is None:
            report.skipped += 1
            continue

        if language_code not in block_by_language:
            block_by_language[language_code] = await asyncio.to_thread(
                register_update_block, language_code, updates
            )
        block_hash = block_by_language[language_code]
        latest_id = updates[0].get("id")
        markers: dict[str, Any] = {
            "last_update_signature": latest_signature,
            "last_update_block_hash": block_hash,
        }
        if isinstance(latest_id, int):
            markers["last_update_id"] = latest_id

        if not new_updates:
            report.up_to_date += 1
            if all(
                subscription_data.get(key) == value for key, value in markers.items()
            ):
                continue
            if not marker_found:
                logger.warning(
                    f"Previous update marker missing for chat {chat_id} "
                    f"(lang: {language_code}); resetting baseline"
                )
            subscriptions_changed = True
            await asyncio.to_thread(
                save_delivery_state, chat_id, subscription_data, markers, language_code
            )
            continue

        # Send notification
        try:
            await send_update_notification(
                application, chat_id, language_code, new_updates
            )

            # Record each successful send before moving on to the next chat.
            await asyncio.to_thread(
                save_delivery_state,
                chat_id,
                subscription_data,
                markers,
                language_code,
                new_updates,
            )
            notification_count += 1
            report.notified += 1
            subscriptions_changed = True

        except Exception as e:
            logger.error(f"Error sending notification to {chat_id}: {e}")
            report.failed += 1

    if notification_count > 0:
        logger.info(f"Sent notifications to {notification_count} subscribers")
    elif subscriptions_changed:
        logger.info("Updated subscription markers without sending notifications")
    logger.info(
        "Delivery batch processed %d subscription(s) in %.2fs",
        len(subscriptions),
        time.monotonic() - started,
    )
    return report


async def select_queued_releases(
    language: str,
    subscription: dict[str, Any],
    updates: list[dict[str, Any]],
    legacy_candidates: list[dict[str, Any]],
    queued: QueuedReleases,
    cache: dict[tuple[str, str], set[str] | None],
) -> list[dict[str, Any]]:
    """Compare new publications against a subscriber's previous full snapshot."""

    async def identities(block_hash: str) -> set[str] | None:
        key = (language, block_hash)
        if key not in cache:
            signatures = await asyncio.to_thread(database.load_block_signatures, *key)
            cache[key] = (
                {database.release_identity_from_signature(item) for item in signatures}
                if signatures is not None
                else None
            )
        return cache[key]

    baseline_hash = subscription.get("last_update_block_hash")
    baseline = (
        await identities(baseline_hash) if isinstance(baseline_hash, str) else None
    )
    unseen = set(queued.identities)
    if queued.includes_legacy_job:
        unseen.update(
            database.release_identity(item.get("name"), item.get("date"))
            for item in legacy_candidates
        )
    if baseline is not None:
        unseen.difference_update(baseline)
    candidates = updates if baseline is not None else legacy_candidates
    last_delivery = subscription.get("last_notified_at")
    may_be_retry = (
        queued.includes_legacy_job
        or not queued.oldest_observation
        or not isinstance(last_delivery, str)
        or last_delivery >= queued.oldest_observation
    )
    history = subscription.get("notified_update_blocks")
    if may_be_retry and isinstance(history, list):
        for item in reversed(history):
            if not unseen:
                break
            if isinstance(item, dict) and item.get("language_code") == language:
                block_hash = item.get("hash")
                if isinstance(block_hash, str):
                    unseen.difference_update(await identities(block_hash) or ())

    selected = []
    for item in candidates:
        identity = database.release_identity(item.get("name"), item.get("date"))
        if identity in unseen:
            selected.append(item)
            unseen.remove(identity)
    return sorted(selected, key=lambda item: str(item.get("date") or ""), reverse=True)


def get_confirmed_delivery_signature(
    subscription_data: dict[str, Any], updates: list[dict[str, Any]]
) -> str | None:
    """Resolve the latest update Telegram confirmed for a subscriber."""
    signature = subscription_data.get("last_notified_update_signature")
    if isinstance(signature, str) and signature:
        return signature

    update_hash = subscription_data.get("last_notified_update_hash")
    if isinstance(update_hash, str) and update_hash:
        for update_item in updates:
            if build_update_hash(update_item) == update_hash:
                return build_update_signature(update_item)

    # Legacy subscriptions may predate the confirmed-delivery fields.
    return get_last_update_signature(subscription_data, updates)


def get_last_update_signature(
    subscription_data: dict[str, Any], updates: list[dict[str, Any]]
) -> str | None:
    """
    Resolve the last delivered update signature for a subscription.

    Args:
        subscription_data: Per-user subscription dictionary.
        updates: Current update list for the selected language.

    Returns:
        Last known update signature, if available.
    """
    signature = subscription_data.get("last_update_signature")
    if isinstance(signature, str) and signature:
        return signature

    legacy_id = subscription_data.get("last_update_id")
    if isinstance(legacy_id, int):
        for update_item in updates:
            if update_item.get("id") == legacy_id:
                return build_update_signature(update_item)

    return None


def get_new_updates_since_signature(
    updates: list[dict[str, Any]], last_signature: str | None
) -> tuple[list[dict[str, Any]], str | None, bool]:
    """
    Compute unseen updates using a content-based marker.

    Args:
        updates: Current language updates ordered from newest to oldest.
        last_signature: Previously delivered update signature.

    Returns:
        Tuple with:
        - unseen updates to notify (newest first),
        - latest update signature for persistence,
        - whether the previous marker was found (or not needed).
    """
    if not updates:
        return [], None, True

    latest_signature = build_update_signature(updates[0])
    if not last_signature:
        return [], latest_signature, True

    new_updates: list[dict[str, Any]] = []
    for update_item in updates:
        if build_update_signature(update_item) == last_signature:
            return new_updates, latest_signature, True
        new_updates.append(update_item)

    # Apple sometimes edits the target or URL of historical rows. Those edits
    # change the full signature, but they must not turn years of old releases
    # into "new" notifications. Recover the boundary using the stable release
    # identity (normalized name + date), then fall back to the marker date when
    # the original row was removed from the table.
    marker_parts = last_signature.split("|", 3)
    if len(marker_parts) >= 3:
        marker_name = " ".join(marker_parts[0].split()).casefold()
        marker_date = marker_parts[2].strip()
        for position, update_item in enumerate(updates):
            update_name = " ".join(str(update_item.get("name", "")).split()).casefold()
            update_date = str(update_item.get("date", "")).strip()
            if update_name == marker_name and update_date == marker_date:
                return updates[:position], latest_signature, True

        if marker_date:
            newer_updates = [
                update_item
                for update_item in updates
                if str(update_item.get("date", "")).strip() > marker_date
            ]
            if newer_updates:
                return newer_updates, latest_signature, False

    return [], latest_signature, False


async def send_update_notification(
    application: AnyApplication,
    chat_id: str,
    language_code: str,
    new_updates: list[dict[str, Any]],
) -> None:
    """
    Send a notification about new updates to a subscriber.

    Args:
        application: The Telegram application instance
        chat_id: Chat ID to send notification to
        language_code: Language code for translations
        new_updates: List of new update dictionaries
    """
    # Get display name for the language
    display_name = LANGUAGE_NAME_MAP.get(
        language_code, language_code.upper().replace("-", "/")
    )

    # Build header message
    header = get_translation(language_code, "new_updates_header")
    header += f"\n_{display_name}_\n\n"

    # Build message with updates
    message = legacy_markdown_to_commonmark(header)
    for idx, update in enumerate(new_updates, 1):
        message += format_update_line_markdown(update, idx)

    # Send message
    await application.bot.send_message(
        chat_id=int(chat_id),
        text=render_telegram_markdown(message),
        parse_mode="MarkdownV2",
        disable_web_page_preview=True,
    )

    logger.info(f"Sent {len(new_updates)} updates to chat {chat_id}")


async def check_and_notify_new_version(application: AnyApplication) -> None:
    """
    Detect a new bot version and send release announcements to all active subscribers.

    Compares the version in config.json against the last version recorded in
    data/bot_version.json. When they differ, each active subscriber receives a
    short notification in their registered language summarising what changed.
    After notifications are dispatched the tracker file is updated so the
    announcements are sent only once per release.

    Args:
        application: The Telegram application instance
    """
    current_version = load_config_version()
    if not current_version:
        logger.warning(
            "Could not read version from config.json; skipping version check"
        )
        return

    version_data = load_bot_version()
    last_notified = version_data.get("last_notified_version", "")

    if current_version == last_notified:
        logger.info(f"Version {current_version} already announced; skipping")
        return

    logger.info(
        f"New version detected: {current_version} (was: {last_notified or 'none'})"
    )

    if last_notified:
        # Only notify when upgrading from a previously announced version, not on
        # the very first boot when there is no history yet.
        await send_version_notifications(application, current_version)

    # Record the current version so notifications fire only once
    version_data["last_notified_version"] = current_version
    save_bot_version(version_data)


async def check_resource_alerts(application: AnyApplication) -> None:
    admin_id = str(load_admin_user_id()).strip()
    if not admin_id.isdecimal() or int(admin_id) <= 0:
        return
    snapshots = await asyncio.to_thread(database.load_resource_state)
    readings = resource_monitor.pressure_readings(snapshots, time.time())
    if readings is None:
        return
    previous = snapshots.get("alerts", {})
    alert_state, pending = resource_monitor.evaluate_pressure(readings, previous)
    if alert_state != previous:
        await asyncio.to_thread(database.save_resource_state, "alerts", alert_state)
    if pending:
        lang = await asyncio.to_thread(get_user_language, admin_id)
        message = format_resource_alert(lang, readings, pending)
        await application.bot.send_message(chat_id=int(admin_id), text=message)
        for kind in pending:
            alert_state[kind]["sent"] = True
            alert_state[kind]["last_sent"] = readings["sampled_at"]
        await asyncio.to_thread(database.save_resource_state, "alerts", alert_state)


async def watch_resource_alerts(application: AnyApplication) -> None:
    while True:
        try:
            await check_resource_alerts(application)
        except Exception:
            logger.exception("Resource alert check failed and will retry")
        await asyncio.sleep(30)


async def run_bot_service(token: str) -> None:
    """
    Run the bot service main loop.

    Args:
        token: Telegram bot token
    """
    logger.info("Starting bot service...")

    # Create application
    application = create_application(token)

    # Initialize and start
    await application.initialize()
    await application.start()

    # Start polling
    logger.info("Starting polling...")
    assert application.updater is not None, "Application must be built with an Updater"
    await application.updater.start_polling(
        allowed_updates=["message", "callback_query", "my_chat_member"]
    )
    logger.info("Bot is running and polling for updates")

    alerts = asyncio.create_task(watch_resource_alerts(application))
    try:
        await poll_notifications(application)
    finally:
        alerts.cancel()
        with suppress(asyncio.CancelledError):
            await alerts
        logger.info("Stopping bot...")
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        logger.info("Bot stopped successfully")


async def poll_notifications(application: AnyApplication) -> None:
    # Main loop: check for new updates periodically
    check_interval = 30  # Check every 30 seconds

    while not _shutdown_event.is_set():
        for check in (check_for_new_updates, check_for_scraping_errors):
            try:
                await check(application)
            except Exception:
                logger.exception(
                    "%s failed and will retry on the next poll", check.__name__
                )

        try:
            await asyncio.wait_for(_shutdown_event.wait(), timeout=check_interval)
        except asyncio.TimeoutError:
            pass


def load_config(config_file: str = "config.json") -> dict[str, str]:
    """
    Load configuration from JSON file.

    Args:
        config_file: Path to the config file

    Returns:
        Dictionary with configuration values

    Raises:
        FileNotFoundError: If config file doesn't exist
        json.JSONDecodeError: If config file is not valid JSON
    """
    config_path = Path(config_file)
    if not config_path.exists():
        raise FileNotFoundError(
            f"Configuration file not found: {config_file}\n"
            f"Please create a config.json file with your telegram_bot_token"
        )

    with open(config_path, encoding="utf-8") as f:
        config: dict[str, str] = json.load(f)

    return config


def main() -> None:
    """Main entry point for the bot service."""
    database.initialize_database()
    database.requeue_interrupted_jobs("updates")
    # Setup signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    logger.info("=" * 60)
    logger.info("CrazyOnes Bot Service")
    logger.info("=" * 60)

    # Load configuration
    try:
        config = load_config()
        token = config.get("telegram_bot_token", "")

        if not token or token == "YOUR_TELEGRAM_BOT_TOKEN_HERE":
            logger.error("No valid token found in config.json")
            sys.exit(1)

        logger.info("Token loaded from config.json")

    except FileNotFoundError as e:
        logger.error(str(e))
        sys.exit(1)
    except Exception as e:
        logger.error(f"Error loading configuration: {e}")
        sys.exit(1)

    # Run the service
    try:
        with resource_monitor.BOT.running():
            asyncio.run(run_bot_service(token))
    except KeyboardInterrupt:
        logger.info("Bot service interrupted by user")
    except Exception as e:
        logger.error(f"Fatal error in bot service: {e}", exc_info=True)
        sys.exit(1)

    logger.info("Bot service shut down")


if __name__ == "__main__":
    main()
