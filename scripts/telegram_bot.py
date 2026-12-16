#!/usr/bin/env python3
"""
Telegram bot module for Apple Updates notifications.

This bot communicates in English and allows users to subscribe to Apple Updates
in their preferred language. It tracks subscriptions and sends updates accordingly.
"""

import asyncio
import difflib
import hashlib
import json
import logging
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from telegram import (
    Chat,
    ChatMember,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegramify_markdown import markdownify

try:
    from . import database, resource_monitor
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]
    import resource_monitor  # type: ignore[import-not-found,no-redef]

try:
    # Try relative import (when used as a module)
    from .generate_language_names import LANGUAGE_NAME_MAP
except ImportError:
    # Fall back to absolute import (when run directly)
    from generate_language_names import (  # type: ignore[import-not-found,no-redef]
        LANGUAGE_NAME_MAP,
    )

# Subscriptions file path
SUBSCRIPTIONS_FILE = "data/subscriptions.json"

# Bot version tracking file path
BOT_VERSION_FILE = "data/bot_version.json"

# Content-addressed record of update blocks used as notification baselines.
UPDATE_BLOCKS_FILE = "data/update_blocks.json"

# Default language for new subscriptions
DEFAULT_LANGUAGE = "en-us"

# Supported group chat types for automatic about message
SUPPORTED_GROUP_TYPES = {Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL}

# Apple OS name patterns for tag extraction
APPLE_OS_PATTERNS = ["ios", "ipados", "macos", "watchos", "tvos", "visionos"]

# Pre-compiled regex patterns for OS name extraction (for performance)
# Compiled once at module import time, then reused for all extractions
# Using word boundaries (\b) to prevent false positives (e.g., "notmacos")
APPLE_OS_REGEX_PATTERNS = {
    pattern: re.compile(r"\b" + re.escape(pattern) + r"\b")
    for pattern in APPLE_OS_PATTERNS
}

# Valid bot commands for fuzzy matching
VALID_COMMANDS = ["start", "stop", "updates", "language", "about", "help", "version"]

# Fuzzy matching cutoff thresholds
FUZZY_CUTOFF_TAGS = 0.5  # Lower threshold for OS tags (more lenient for typos)
FUZZY_CUTOFF_COMMANDS = 0.6  # Higher threshold for commands (stricter matching)

logger = logging.getLogger(__name__)

# Cache for loaded translation files
_TRANSLATION_CACHE: dict[str, dict[str, str]] = {}

# Fallback locale by base language when a region file is incomplete/untranslated
BASE_LANGUAGE_FALLBACKS = {
    "es": "es-es",
}


def load_translation_file(lang_code: str) -> dict[str, str]:
    """
    Load translation strings from JSON file for a given language.

    Args:
        lang_code: Language code (e.g., 'en-us', 'es-es')

    Returns:
        Dictionary with translation strings
    """
    # Check cache first
    if lang_code in _TRANSLATION_CACHE:
        return _TRANSLATION_CACHE[lang_code]

    # Determine the file path
    # First try the exact language code (e.g., 'en-us.json')
    script_dir = Path(__file__).parent
    translations_dir = script_dir / "translations"
    lang_file = translations_dir / f"{lang_code}.json"

    # If not found, try strings.json as default
    if not lang_file.exists():
        lang_file = translations_dir / "strings.json"

    # If strings.json doesn't exist either, return empty dict
    if not lang_file.exists():
        logger.warning(f"Translation file not found for {lang_code}, using empty dict")
        return {}

    try:
        with open(lang_file, encoding="utf-8") as f:
            translations: dict[str, str] = json.load(f)
            # Cache the loaded translations
            _TRANSLATION_CACHE[lang_code] = translations
            return translations
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"Error loading translation file {lang_file}: {e}")
        return {}


def get_translation(lang_code: str, key: str, **kwargs: Any) -> str:
    """
    Get translated text for a given language code and key.

    Args:
        lang_code: Language code (e.g., 'en-us', 'es-es')
        key: Translation key
        **kwargs: Format arguments for the translation string

    Returns:
        Translated and formatted string
    """
    # Try to load translations for the exact language code first
    exact_translations = load_translation_file(lang_code)
    default_translations = load_translation_file("strings")

    base_lang = lang_code.split("-", 1)[0].lower()
    fallback_lang_code = BASE_LANGUAGE_FALLBACKS.get(base_lang)
    fallback_translations: dict[str, str] = {}
    if fallback_lang_code and fallback_lang_code != lang_code:
        fallback_translations = load_translation_file(fallback_lang_code)

    # Pick best text by priority:
    # 1) Exact locale
    # 2) Base-language fallback locale (e.g., es-es for es-cl)
    # 3) Default strings
    text = exact_translations.get(key, "")
    if not text:
        text = fallback_translations.get(key, "")
    if not text:
        text = default_translations.get(key, "")

    # If exact locale value is effectively untranslated (same as default),
    # prefer the base-language fallback when it has a localized value.
    default_text = default_translations.get(key, "")
    fallback_text = fallback_translations.get(key, "")
    if (
        text
        and text == default_text
        and fallback_text
        and fallback_text != default_text
    ):
        text = fallback_text

    # If still not found, log warning and return key
    if not text:
        logger.warning(f"Translation key '{key}' not found for language '{lang_code}'")
        return key

    # Apply markdown formatting to specific placeholders before formatting
    # This ensures markdown is hardcoded in Python, not in translation files
    formatted_kwargs = kwargs.copy() if kwargs else {}

    # Apply markdown to display_name if present
    if "display_name" in formatted_kwargs and key in [
        "start_welcome",
        "updates_header",
        "updates_found_tag",
        "language_updated",
        "language_not_subscribed",
        "language_selected",
    ]:
        if key == "start_welcome":
            formatted_kwargs["display_name"] = f"_{formatted_kwargs['display_name']}_"
        elif key in ["updates_header", "updates_found_tag"]:
            formatted_kwargs["display_name"] = f"_{formatted_kwargs['display_name']}_"
        elif key in [
            "language_updated",
            "language_not_subscribed",
            "language_selected",
        ]:
            formatted_kwargs["display_name"] = f"*{formatted_kwargs['display_name']}*"

    # Apply markdown to tag if present
    if "tag" in formatted_kwargs and key in [
        "updates_found_tag",
        "updates_not_found_tag",
        "updates_not_found_no_suggestions",
    ]:
        formatted_kwargs["tag"] = f"*{formatted_kwargs['tag']}*"

    # Apply markdown to command and suggestion if present
    # Note: The "/" is already in the translation template,
    # no additional formatting needed
    # Commands and suggestions are shown as plain text without backticks

    # Apply markdown to language_code if present
    if "language_code" in formatted_kwargs and key == "language_not_found":
        formatted_kwargs["language_code"] = f"`{formatted_kwargs['language_code']}`"

    # Format with kwargs if provided
    try:
        result = text.format(**formatted_kwargs) if formatted_kwargs else text
    except KeyError as e:
        logger.error(
            f"Missing format argument {e} for key '{key}' in language '{lang_code}'"
        )
        result = text

    # Apply markdown to specific patterns in the result for certain keys
    # These patterns are language-independent and can be safely replaced

    # Headers and titles - wrap with bold
    if key == "welcome":
        # Split and format: "*Welcome to Apple Updates Bot!*\n\n..."
        lines = result.split("\n\n", 1)
        if len(lines) >= 2:
            # Bold the first line
            first_line = lines[0]
            result = f"*{first_line}*\n\n{lines[1]}"
    elif key == "language_selected":
        # Split and format: "*Language selected: ...*\n\n..."
        lines = result.split("\n\n", 1)
        if len(lines) >= 2:
            first_line = lines[0]
            result = f"*{first_line}*\n\n{lines[1]}"
    elif key == "start_welcome":
        # Split and format: "*Welcome to CrazyOnes Bot!*\n\n..."
        lines = result.split("\n\n", 1)
        if len(lines) >= 2:
            result = f"*{lines[0]}*\n\n{lines[1]}"
    elif key == "recent_updates_header":
        # Format: "*Here are the {count} most recent Apple Updates:*\n"
        result = f"*{result.rstrip()}*"
    elif key == "new_updates_header":
        # Format: "*New Apple Updates*\n"
        result = f"*{result.rstrip()}*"
    elif key == "stop_confirmation":
        # Format: "*CrazyOnes - Subscription stopped*\n\n..."
        lines = result.split("\n\n", 1)
        if len(lines) >= 2:
            result = f"*{lines[0]}*\n\n{lines[1]}"
    elif key == "about_message":
        # Format: "*CrazyOnes* is a _Telegram bot_ that keeps you updated...
        # \n\n...Developed by [Geek-MD](url)"
        lines = result.split("\n\n")
        if len(lines) >= 3:
            # First line: "*CrazyOnes* is a _Telegram bot_ that..."
            words = lines[0].split(" ", 1)
            if len(words) >= 2:
                # Check if "is a Telegram bot"
                remaining = words[1]
                if "Telegram bot" in remaining:
                    remaining = remaining.replace("Telegram bot", "_Telegram bot_")
                result = f"*{words[0]}* {remaining}\n\n{lines[1]}\n\n{lines[2]}"
                # Add link to Geek-MD
                if "Geek-MD" in result:
                    result = result.replace(
                        "Geek-MD", "[Geek-MD](https://github.com/Geek-MD/CrazyOnes)"
                    )
    elif key == "help_title":
        # Format: "*CrazyOnes - Help*\n\n"
        result = f"*{result.rstrip()}*\n\n"
    elif key == "help_commands":
        # Format: "_Available Commands_\n"
        result = f"_{result.rstrip()}_\n"
    elif key == "help_how_it_works":
        # Format: "_How it works_\n"
        result = f"_{result.rstrip()}_\n"
    elif key in [
        "help_start",
        "help_stop",
        "help_updates",
        "help_updates_tag",
        "help_language",
        "help_about",
        "help_version",
        "help_help",
        "help_get_started",
        "help_rebuild",
        "help_subscribers",
    ]:
        # Keep command text in plain format (no italics)
        pass
    elif key == "help_commands_admin":
        # Format: "_Admin Commands_\n"
        result = f"_{result.rstrip()}_\n"
    elif key == "subscribers_title":
        # Format: "*CrazyOnes - Subscriber Report*\n\n"
        result = f"*{result.rstrip()}*\n\n"
    elif key == "subscribers_breakdown":
        # Format: "_Breakdown_\n"
        result = f"_{result.rstrip()}_\n"
    elif key == "updates_header":
        # Format: "*CrazyOnes - Apple Updates* - _{display_name}_\n\n..."
        # The display_name is already formatted as italic from earlier processing
        lines = result.split("\n\n", 1)
        if len(lines) >= 2:
            # Split the first line to separate the prefix from display_name
            first_line = lines[0]
            # Split at the last occurrence of " - " to separate prefix from display_name
            # The display_name part will be italicized (e.g., "_English/USA_")
            parts = first_line.rsplit(" - ", 1)
            if len(parts) == 2 and "_" in parts[1]:
                # Successfully split and display_name appears to be italicized
                prefix = parts[0]
                display_name_part = parts[1]
                result = f"*{prefix}* - {display_name_part}\n\n{lines[1]}"
            else:
                # Fallback: bold the entire first line
                result = f"*{first_line}*\n\n{lines[1]}"
    elif key == "updates_found_tag":
        # Format: "*CrazyOnes - Apple Updates* - _{display_name}_\n\n..."
        # The display_name is already formatted as italic from earlier processing
        lines = result.split("\n\n", 2)
        if len(lines) >= 3:
            # Split the first line to separate the prefix from display_name
            first_line = lines[0]
            # Split at the last occurrence of " - " to separate prefix from display_name
            # The display_name part will be italicized (e.g., "_English/USA_")
            parts = first_line.rsplit(" - ", 1)
            if len(parts) == 2 and "_" in parts[1]:
                # Successfully split and display_name appears to be italicized
                prefix = parts[0]
                display_name_part = parts[1]
                result = (
                    f"*{prefix}* - {display_name_part}\n\n"
                    f"{lines[1]}\n\n{lines[2].rstrip()}\n\n"
                )
            else:
                # Fallback: bold the entire first line
                result = f"*{first_line}*\n\n{lines[1]}\n\n{lines[2].rstrip()}\n\n"
    elif key == "language_list_header":
        # Format: "*CrazyOnes - Available Languages*\n\n"
        result = f"*{result.rstrip()}*\n\n"
    elif key == "language_updated":
        result = result.replace("/updates", "_/updates_")
    elif key == "language_not_subscribed":
        result = result.replace("/updates", "_/updates_")
    elif key == "language_list_footer":
        # Keep footer text in plain format (no code formatting)
        pass
    elif key == "language_invalid_format":
        result = result.replace("/language", "`/language`")
    elif key == "updates_not_found_tag":
        result = result.replace("/updates [tag]", "`/updates [tag]`")
    elif key == "updates_not_found_no_suggestions":
        result = result.replace("/updates", "`/updates`")
    elif key == "version_message":
        # Format: "*CrazyOnes v{version}*"
        result = f"*{result.rstrip()}*"
    elif key == "version_notification_header":
        # Format: "*CrazyOnes v{version} is now running*\n"
        result = f"*{result.rstrip()}*\n"
    elif key == "update_format_link" and "url" in kwargs:
        # Special case: return markdown link directly
        return f"[More info]({kwargs['url']})"

    return result


def load_subscriptions(
    active_languages: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Load subscriptions from JSON file.

    Returns:
        Dictionary with chat_id as keys and subscription data as values.
        Each subscription contains:
            language_code: Language preference (default: en-us)
            active: Whether the subscription is active (True/False)
            last_update_id: ID of the last update sent (None if never sent)
            last_update_signature: Signature of latest delivered update
    """
    if SUBSCRIPTIONS_FILE == "data/subscriptions.json":
        return database.load_subscriptions(active_languages)
    path = Path(SUBSCRIPTIONS_FILE)
    if not path.exists():
        return {}

    with open(path, encoding="utf-8") as f:
        data: dict[str, dict[str, Any]] = json.load(f)
        return data


def save_subscriptions(subscriptions: dict[str, dict[str, Any]]) -> None:
    """
    Save subscriptions to JSON file.

    Subscriptions are sorted alphabetically by chat_id.

    Args:
        subscriptions: Dictionary with chat_id as keys and subscription data.
            Each subscription should contain:
                language_code: Language preference
                active: Whether the subscription is active
                last_update_id: ID of last update sent (optional, None if never sent)
                last_update_signature: Signature marker for new-update detection
    """
    if SUBSCRIPTIONS_FILE == "data/subscriptions.json":
        database.save_subscriptions(subscriptions)
        return
    path = Path(SUBSCRIPTIONS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            temporary_path = Path(f.name)
            json.dump(subscriptions, f, indent=2, ensure_ascii=False, sort_keys=True)
        temporary_path.replace(path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def save_subscription(chat_id: str, subscription: dict[str, Any]) -> None:
    """Persist one subscription efficiently when SQLite is active."""
    if SUBSCRIPTIONS_FILE == "data/subscriptions.json":
        database.save_subscription(chat_id, subscription)
        return
    subscriptions = load_subscriptions()
    subscriptions[chat_id] = subscription
    save_subscriptions(subscriptions)


def load_bot_version() -> dict[str, str]:
    """
    Load bot version tracking data from JSON file.

    Returns:
        Dictionary with version tracking data.
        Contains:
            last_notified_version: Version string of the last announced release
    """
    if BOT_VERSION_FILE == "data/bot_version.json":
        return database.get_app_state()
    path = Path(BOT_VERSION_FILE)
    if not path.exists():
        return {}

    with open(path, encoding="utf-8") as f:
        data: dict[str, str] = json.load(f)
        return data


def save_bot_version(version_data: dict[str, str]) -> None:
    """
    Save bot version tracking data to JSON file.

    Args:
        version_data: Dictionary with version tracking fields.
    """
    if BOT_VERSION_FILE == "data/bot_version.json":
        for key, value in version_data.items():
            database.set_app_state(key, value)
        return
    path = Path(BOT_VERSION_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(version_data, f, indent=2, ensure_ascii=False, sort_keys=True)


def load_config_version(config_file: str = "config.json") -> str:
    """
    Read the version string from config.json.

    Args:
        config_file: Path to the config file.

    Returns:
        Version string, or empty string if not found.
    """
    config_path = Path(config_file)
    if not config_path.exists():
        return ""

    try:
        with open(config_path, encoding="utf-8") as f:
            config: dict[str, str] = json.load(f)
            return config.get("version", "")
    except (OSError, json.JSONDecodeError):
        return ""


def parse_latest_changelog_entry(changelog_file: str = "CHANGELOG.md") -> str:
    """
    Parse the latest version entry from CHANGELOG.md.

    Returns the body of the first version section (everything between
    the first and second ``## [x.y.z]`` headings).

    Args:
        changelog_file: Path to the CHANGELOG.md file.

    Returns:
        Changelog body for the latest release, or empty string if not found.
    """
    changelog_path = Path(changelog_file)
    if not changelog_path.exists():
        return ""

    try:
        text = changelog_path.read_text(encoding="utf-8")
    except OSError:
        return ""

    # Find the first version heading (## [x.y.z] - YYYY-MM-DD)
    version_heading = re.compile(r"^## \[", re.MULTILINE)
    matches = list(version_heading.finditer(text))

    if not matches:
        return ""

    start = matches[0].start()
    end = matches[1].start() if len(matches) > 1 else len(text)

    entry = text[start:end].strip()

    # Remove the heading line itself (first line) and return only the body
    lines = entry.split("\n", 1)
    if len(lines) < 2:
        return ""

    return lines[1].strip()


def load_admin_user_id(config_file: str = "config.json") -> str:
    """
    Read the admin user ID from config.json.

    Args:
        config_file: Path to the config file.

    Returns:
        Admin user ID string, or empty string if not configured.
    """
    config_path = Path(config_file)
    if not config_path.exists():
        return ""

    try:
        with open(config_path, encoding="utf-8") as f:
            config: dict[str, str] = json.load(f)
            return config.get("admin_user_id", "")
    except (OSError, json.JSONDecodeError):
        return ""


def is_admin(user_id: int) -> bool:
    """
    Check if a Telegram user is the configured administrator.

    Args:
        user_id: Telegram user ID to check.

    Returns:
        True if the user is the configured admin, False otherwise.
    """
    admin_user_id = load_admin_user_id()
    if not admin_user_id:
        return False
    return str(user_id) == str(admin_user_id)


def count_subscribers() -> dict[str, int]:
    """
    Count active subscribers broken down by chat type.

    For subscriptions that include a stored ``chat_type`` field, the exact type
    is used.  For legacy entries without that field a heuristic is applied:
    positive chat IDs are classified as private users; negative IDs as groups.

    Returns:
        Dictionary with keys ``total``, ``users``, ``channels``, and ``groups``.
    """
    subscriptions = load_subscriptions()
    total = 0
    users = 0
    channels = 0
    groups = 0

    for chat_id, data in subscriptions.items():
        if not data.get("active", False):
            continue
        total += 1

        chat_type = data.get("chat_type", "")
        if chat_type == Chat.PRIVATE:
            users += 1
        elif chat_type == Chat.CHANNEL:
            channels += 1
        elif chat_type in (Chat.GROUP, Chat.SUPERGROUP):
            groups += 1
        else:
            # Fallback heuristic based on chat_id sign
            try:
                if int(chat_id) > 0:
                    users += 1
                else:
                    groups += 1
            except ValueError:
                logger.warning(
                    f"Subscription has non-integer chat_id {chat_id!r}; "
                    "skipping breakdown classification"
                )

    return {"total": total, "users": users, "channels": channels, "groups": groups}


def get_user_language(chat_id: str) -> str:
    """
    Get the user's language preference from subscriptions.

    Args:
        chat_id: Chat ID to look up

    Returns:
        Language code (defaults to DEFAULT_LANGUAGE if not found)
    """
    subscriptions = load_subscriptions()
    if chat_id in subscriptions:
        lang_code = subscriptions[chat_id].get("language_code", DEFAULT_LANGUAGE)
        # Ensure we return a string
        return str(lang_code) if lang_code else DEFAULT_LANGUAGE
    return DEFAULT_LANGUAGE


def is_subscription_active(chat_id: str) -> bool:
    """
    Check if a subscription is active.

    Args:
        chat_id: Chat ID to check

    Returns:
        True if subscription exists and is active, False otherwise
    """
    subscriptions = load_subscriptions()
    if chat_id in subscriptions:
        active = subscriptions[chat_id].get("active", False)
        # Ensure we return a bool
        return bool(active) if active is not None else False
    return False


def load_language_urls() -> dict[str, str]:
    """
    Load available language URLs.

    Returns:
        Dictionary mapping language codes to URLs
    """
    return database.load_languages()


def load_updates_for_language(language_code: str) -> list[dict[str, Any]]:
    """
    Load updates for a specific language.

    Args:
        language_code: Language code (e.g., 'en-us')

    Returns:
        List of update dictionaries
    """
    legacy_path = Path(f"data/updates/{language_code}.json")
    if legacy_path.exists():
        with legacy_path.open(encoding="utf-8") as file:
            data: list[dict[str, Any]] = json.load(file)
            return data
    return database.load_updates(language_code)


def build_update_signature(update_item: dict[str, Any]) -> str:
    """
    Build a stable signature for a security update item.

    Args:
        update_item: Update dictionary loaded from JSON.

    Returns:
        Deterministic signature string for the update.
    """
    name = str(update_item.get("name", "")).strip()
    target = str(update_item.get("target", "")).strip()
    date = str(update_item.get("date", "")).strip()
    url = str(update_item.get("url", "")).strip()
    return f"{name}|{target}|{date}|{url}"


def build_update_hash(update_item: dict[str, Any]) -> str:
    """Return the SHA-256 hash of an update's stable signature."""
    signature = build_update_signature(update_item)
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def format_update_number(number: int) -> str:
    """Format a numbered-list prefix as nested CommonMark emphasis."""
    return f"***{number}.***"


def escape_commonmark_text(value: object) -> str:
    """Keep dynamic Apple text literal before telegramify-markdown parses it."""
    return re.sub(r"([\\`*_[\]<>~|])", r"\\\1", str(value))


def format_update_line_markdown(
    update_item: dict[str, Any], number: int, *, date_first: bool = False
) -> str:
    """Format one update line as standard Markdown for telegramify-markdown."""
    name = escape_commonmark_text(update_item.get("name", "Unknown"))
    target = escape_commonmark_text(update_item.get("target", "N/A"))
    date = escape_commonmark_text(update_item.get("date", "N/A"))
    url = update_item.get("url")
    rendered_name = name
    if url:
        safe_url = quote(str(url), safe=":/?&=#%+,-._~")
        rendered_name = f"[{name}]({safe_url})"

    prefix = format_update_number(number)
    if date_first:
        return f"{prefix} {date} - {rendered_name} - {target}\n"
    return f"{prefix} {rendered_name} - {target} - {date}\n"


def legacy_markdown_to_commonmark(text: str) -> str:
    """Convert the bot's legacy Telegram header markup to standard Markdown."""
    rendered = re.sub(r"\*([^*\n]+)\*", r"**\1**", text)
    return re.sub(r"_([^_\n]+)_", r"*\1*", rendered)


def render_telegram_markdown(markdown: str) -> str:
    """Render standard Markdown as correctly escaped Telegram MarkdownV2."""
    return markdownify(markdown, latex_escape=False)


def find_update_by_hash(update_hash: str) -> dict[str, Any] | None:
    """Find an update matching a SHA-256 hash in any available locale."""
    normalized_hash = update_hash.strip().casefold()
    if not re.fullmatch(r"[0-9a-f]{64}", normalized_hash):
        return None

    updates_dir = Path("data/updates")
    if not updates_dir.exists():
        return None

    for update_file in sorted(updates_dir.glob("*.json")):
        language_code = update_file.stem
        for update_item in load_updates_for_language(language_code):
            if build_update_hash(update_item) == normalized_hash:
                return update_item
    return None


def utc_now_isoformat() -> str:
    """Return the current UTC time in an ISO-8601 representation."""
    return datetime.now(timezone.utc).isoformat()


def _newest_signature_for_language(
    language_code: str, signatures: list[str]
) -> str | None:
    """Choose the newest known signature using the current language ordering."""
    candidates = set(signatures)
    if not candidates:
        return None
    for update_item in load_updates_for_language(language_code):
        signature = build_update_signature(update_item)
        if signature in candidates:
            return signature
    return signatures[-1]


def get_subscription_last_update_hash(subscription: dict[str, Any]) -> str | None:
    """Resolve the hash of the latest update delivered to a subscriber."""
    delivered_hash = subscription.get("last_notified_update_hash")
    if isinstance(delivered_hash, str) and delivered_hash:
        return delivered_hash

    delivered_signature = subscription.get("last_notified_update_signature")
    if isinstance(delivered_signature, str) and delivered_signature:
        return hashlib.sha256(delivered_signature.encode("utf-8")).hexdigest()

    language_code = str(subscription.get("language_code") or DEFAULT_LANGUAGE)
    history = subscription.get("notified_update_blocks")
    if isinstance(history, list):
        registry = load_update_blocks()
        for entry in reversed(history):
            if not isinstance(entry, dict):
                continue
            entry_language = str(entry.get("language_code") or language_code)
            block_hash = entry.get("hash")
            if not isinstance(block_hash, str):
                continue
            block = registry.get(entry_language, {}).get(block_hash)
            if not isinstance(block, dict):
                continue
            signatures = block.get("update_signatures")
            if not isinstance(signatures, list):
                continue
            valid_signatures = [item for item in signatures if isinstance(item, str)]
            newest = _newest_signature_for_language(entry_language, valid_signatures)
            if newest:
                return hashlib.sha256(newest.encode("utf-8")).hexdigest()

    # Compatibility with versions before 1.5.1, where this marker represented
    # the latest informed update in normal notification flows.
    signature = subscription.get("last_update_signature")
    if isinstance(signature, str) and signature:
        return hashlib.sha256(signature.encode("utf-8")).hexdigest()

    legacy_id = subscription.get("last_update_id")
    if isinstance(legacy_id, int):
        for update_item in load_updates_for_language(language_code):
            if update_item.get("id") == legacy_id:
                return build_update_hash(update_item)

    return None


def build_updates_block_hash(updates: list[dict[str, Any]]) -> str:
    """Return a stable SHA-256 hash for an ordered block of updates."""
    signatures = [build_update_signature(item) for item in updates]
    payload = json.dumps(signatures, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_update_blocks() -> dict[str, dict[str, dict[str, Any]]]:
    """Load the content-addressed update-block registry."""
    if UPDATE_BLOCKS_FILE == "data/update_blocks.json":
        return database.load_update_blocks()
    path = Path(UPDATE_BLOCKS_FILE)
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        data: dict[str, dict[str, dict[str, Any]]] = json.load(f)
        return data


def register_update_block(
    language_code: str,
    updates: list[dict[str, Any]],
    db: sqlite3.Connection | None = None,
) -> str:
    """Persist an update block for a language and return its content hash."""
    block_hash = build_updates_block_hash(updates)
    if UPDATE_BLOCKS_FILE == "data/update_blocks.json":
        database.save_update_block(
            language_code,
            block_hash,
            [build_update_signature(item) for item in updates],
            db,
        )
        return block_hash
    registry = load_update_blocks()
    language_blocks = registry.setdefault(language_code, {})
    language_blocks[block_hash] = {
        "count": len(updates),
        "update_signatures": [build_update_signature(item) for item in updates],
    }

    path = Path(UPDATE_BLOCKS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    with open(temporary_path, "w", encoding="utf-8") as f:
        json.dump(registry, f, indent=2, ensure_ascii=False, sort_keys=True)
    temporary_path.replace(path)
    return block_hash


def record_notified_block(
    subscription: dict[str, Any],
    language_code: str,
    updates: list[dict[str, Any]],
    *,
    updates_newest_first: bool = False,
    db: sqlite3.Connection | None = None,
) -> None:
    """Record the exact block of updates successfully informed to a subscriber."""
    if not updates:
        return
    signatures = [build_update_signature(item) for item in updates]
    newest_signature = (
        signatures[0]
        if updates_newest_first
        else _newest_signature_for_language(language_code, signatures)
    )
    if newest_signature:
        subscription["last_notified_update_signature"] = newest_signature
        subscription["last_notified_update_hash"] = hashlib.sha256(
            newest_signature.encode("utf-8")
        ).hexdigest()
        subscription["last_notified_at"] = utc_now_isoformat()

    block_hash = register_update_block(language_code, updates, db)
    history = subscription.setdefault("notified_update_blocks", [])
    if not isinstance(history, list):
        history = []
        subscription["notified_update_blocks"] = history
    already_recorded = any(
        isinstance(item, dict) and item.get("hash") == block_hash for item in history
    )
    if not already_recorded:
        history.append(
            {"language_code": language_code, "hash": block_hash, "count": len(updates)}
        )


def save_delivery_state(
    chat_id: str,
    previous: dict[str, Any],
    markers: dict[str, Any],
    language_code: str,
    new_updates: list[dict[str, Any]] | None = None,
) -> None:
    """Persist markers without overwriting a subscription changed during sending."""
    subscription = previous | markers
    if SUBSCRIPTIONS_FILE == "data/subscriptions.json":
        expected = json.dumps(previous, ensure_ascii=False)
        with database.connection() as db:
            if new_updates:
                record_notified_block(
                    subscription,
                    language_code,
                    new_updates,
                    updates_newest_first=True,
                    db=db,
                )
            database.update_delivery_markers(db, chat_id, subscription, expected)
    else:
        if new_updates:
            record_notified_block(
                subscription, language_code, new_updates, updates_newest_first=True
            )
        save_subscription(chat_id, subscription)


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /start command. Subscribe user with default language (en-us).

    Creates or activates a subscription with the default language preference.
    Users can change their language preference using /language command.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    chat_id = str(update.effective_chat.id)

    # Load subscriptions
    subscriptions = load_subscriptions()

    chat_type = update.effective_chat.type
    chat_name = getattr(update.effective_chat, "title", None) or getattr(
        update.effective_chat, "full_name", None
    )
    chat_username = getattr(update.effective_chat, "username", None)

    is_new_subscription = chat_id not in subscriptions

    # Check if user already has a subscription
    if not is_new_subscription:
        # User exists, just activate and use their saved language
        subscriptions[chat_id]["active"] = True
        subscriptions[chat_id]["chat_type"] = chat_type
        if chat_name:
            subscriptions[chat_id]["chat_name"] = chat_name
        if chat_username:
            subscriptions[chat_id]["chat_username"] = chat_username
        language_code = subscriptions[chat_id].get("language_code", DEFAULT_LANGUAGE)
    else:
        # New user, create subscription with default language
        subscriptions[chat_id] = {
            "language_code": DEFAULT_LANGUAGE,
            "active": True,
            "chat_type": chat_type,
            "chat_name": chat_name,
            "chat_username": chat_username,
            "subscribed_at": utc_now_isoformat(),
            "last_update_id": None,  # Changed from last_update_index to last_update_id
            "last_update_signature": None,
        }
        language_code = DEFAULT_LANGUAGE

    # Save updated subscriptions
    save_subscriptions(subscriptions)

    # Get display name for the language
    display_name = LANGUAGE_NAME_MAP.get(language_code, language_code.upper())

    # Send welcome message
    welcome_message = get_translation(
        language_code, "start_welcome", display_name=display_name
    )

    await update.message.reply_text(welcome_message, parse_mode="Markdown")

    # New users receive the latest 10 updates immediately and the same call records
    # the latest delivered marker so automatic notifications only send newer items.
    if is_new_subscription:
        await send_recent_updates(update, context, chat_id, language_code)


async def language_selection_callback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle language selection from inline keyboard.

    Args:
        update: Telegram update object
        context: Callback context
    """
    query = update.callback_query
    if not query or not query.data:
        return

    await query.answer()

    if not update.effective_chat:
        return

    chat_id = str(update.effective_chat.id)
    language_code = query.data

    # Load or create subscriptions
    subscriptions = load_subscriptions()

    # Check if this is a first-time subscription
    is_first_time = chat_id not in subscriptions

    # Preserve delivery history when changing language.
    chat_type = update.effective_chat.type
    subscription = subscriptions.setdefault(chat_id, {})
    subscription.update(
        {
            "language_code": language_code,
            "active": True,
            "chat_type": chat_type,
            "last_update_id": subscription.get("last_update_id"),
            "last_update_signature": subscription.get("last_update_signature"),
        }
    )
    if is_first_time:
        subscription["subscribed_at"] = utc_now_isoformat()
    save_subscriptions(subscriptions)

    # Get language display name
    display_name = LANGUAGE_NAME_MAP.get(
        language_code, language_code.upper().replace("-", "/")
    )

    # Send confirmation message in the selected language
    confirmation_message = get_translation(
        language_code, "language_selected", display_name=display_name
    )

    await query.edit_message_text(confirmation_message, parse_mode="Markdown")

    # If first time, send the 10 most recent updates
    if is_first_time:
        await send_recent_updates(update, context, chat_id, language_code)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /stop command. Deactivate user subscription.

    Marks the subscription as inactive but preserves language preference.
    User can reactivate with /start command.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    chat_id = str(update.effective_chat.id)

    # Load subscriptions
    subscriptions = load_subscriptions()

    # Check if user is subscribed
    if chat_id not in subscriptions:
        # Get language from subscription or default to English
        message = get_translation(DEFAULT_LANGUAGE, "not_subscribed")
        await update.message.reply_text(message, parse_mode="Markdown")
        return

    # Get user's language before deactivating
    language_code = subscriptions[chat_id].get("language_code", DEFAULT_LANGUAGE)

    # Deactivate subscription (keep language preference)
    subscriptions[chat_id]["active"] = False
    save_subscriptions(subscriptions)

    # Send confirmation in user's language
    confirmation_message = get_translation(language_code, "stop_confirmation")
    await update.message.reply_text(confirmation_message, parse_mode="Markdown")

    logger.info(f"Subscription deactivated for chat {chat_id}")


async def send_about_message(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> None:
    """
    Send the about message to a chat.

    This is a helper function that can be used by different handlers.

    Args:
        context: Callback context
        chat_id: Chat ID to send the message to
    """
    # Get user's language preference, default to en-us
    subscriptions = load_subscriptions()
    lang_code = DEFAULT_LANGUAGE
    if str(chat_id) in subscriptions:
        lang_code = subscriptions[str(chat_id)].get("language_code", DEFAULT_LANGUAGE)

    about_message = get_translation(lang_code, "about_message")

    await context.bot.send_message(
        chat_id=chat_id, text=about_message, parse_mode="Markdown"
    )


async def about_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /about command. Display information about the bot.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    await send_about_message(context, update.effective_chat.id)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /help command. Display available commands and usage information.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    # Get user's language preference
    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)

    # Build help message from translation strings
    help_message = (
        get_translation(lang_code, "help_title")
        + get_translation(lang_code, "help_commands")
        + get_translation(lang_code, "help_start")
        + get_translation(lang_code, "help_stop")
        + get_translation(lang_code, "help_updates")
        + get_translation(lang_code, "help_updates_tag")
        + get_translation(lang_code, "help_language")
        + get_translation(lang_code, "help_about")
        + get_translation(lang_code, "help_version")
        + get_translation(lang_code, "help_help")
        + get_translation(lang_code, "help_how_it_works")
        + get_translation(lang_code, "help_description")
        + get_translation(lang_code, "help_get_started")
    )

    # Append admin-only commands when the requester is the administrator
    if update.effective_user and is_admin(update.effective_user.id):
        help_message += (
            "\n\n"
            + get_translation(lang_code, "help_commands_admin")
            + get_translation(lang_code, "help_rebuild")
            + get_translation(lang_code, "help_stat")
            + get_translation(lang_code, "help_subscribers")
            + get_translation(lang_code, "help_hash")
            + get_translation(lang_code, "help_force")
        )

    await update.message.reply_text(help_message, parse_mode="Markdown")


def get_all_targets_from_updates(updates: list[dict[str, Any]]) -> set[str]:
    """
    Extract all unique targets from a list of updates.

    Args:
        updates: List of update dictionaries

    Returns:
        Set of unique target strings
    """
    targets: set[str] = set()
    for update in updates:
        target = update.get("target", "")
        if target and target != "N/A":
            # Split by comma to handle multiple targets
            parts = [t.strip() for t in target.split(",")]
            targets.update(parts)
    return targets


def extract_os_names_from_updates(updates: list[dict[str, Any]]) -> set[str]:
    """
    Extract all unique OS names from update names.

    Extracts OS names like "iOS", "macOS", "visionOS", "watchOS", "tvOS", "iPadOS"
    from update names like "iOS 17.2 and iPadOS 17.2", "macOS Sonoma 14.2", etc.

    Uses pre-compiled regex patterns with word boundaries to avoid false positives.

    Args:
        updates: List of update dictionaries

    Returns:
        Set of unique OS names (lowercase)
    """
    os_names: set[str] = set()

    for update in updates:
        name = update.get("name", "").lower()
        # Extract OS names using pre-compiled regex patterns with word boundaries
        for pattern, regex in APPLE_OS_REGEX_PATTERNS.items():
            if regex.search(name):
                os_names.add(pattern)

    return os_names


def filter_updates_by_tag(
    updates: list[dict[str, Any]], tag: str
) -> list[dict[str, Any]]:
    """
    Filter updates by a tag (case-insensitive search in name field).

    Args:
        updates: List of update dictionaries
        tag: Tag to search for (e.g., "ios", "macos")

    Returns:
        Filtered list of updates matching the tag
    """
    tag_lower = tag.lower()
    filtered = []

    for update in updates:
        name = update.get("name", "").lower()
        # Check if tag appears in the name field
        if tag_lower in name:
            filtered.append(update)

    return filtered


def find_similar_tags(
    tag: str, available_tags: set[str], cutoff: float = 0.6
) -> list[str]:
    """
    Find similar tags using fuzzy matching.

    Args:
        tag: The tag to match
        available_tags: Set of available tags
        cutoff: Similarity threshold (0.0 to 1.0)

    Returns:
        List of similar tags sorted by similarity (most similar first)
    """
    # Use difflib to find close matches
    matches = difflib.get_close_matches(
        tag.lower(), [t.lower() for t in available_tags], n=3, cutoff=cutoff
    )

    # Return the original case versions of the matches
    result = []
    for match in matches:
        for original in available_tags:
            if original.lower() == match:
                result.append(original)
                break

    return result


async def updates_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /updates command. Show updates with optional tag filtering.

    Without parameters: Shows the last 10 updates in user's language.
    With parameter (tag): Shows last 10 updates filtered by tag.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    chat_id = str(update.effective_chat.id)

    # Get user's language preference
    language_code = get_user_language(chat_id)

    # Load updates for the user's language
    updates = load_updates_for_language(language_code)

    if not updates:
        message = get_translation(language_code, "updates_no_updates")
        await update.message.reply_text(message)
        return

    # Check if a tag parameter was provided
    args = context.args if context.args else []

    if not args:
        # No parameter - show last 10 updates
        display_name = LANGUAGE_NAME_MAP.get(language_code, language_code.upper())
        header = get_translation(
            language_code, "updates_header", display_name=display_name
        )

        # Get the 10 most recent updates
        recent_updates = updates[:10]

        # Build message with all updates - combining header and updates in one message
        message = legacy_markdown_to_commonmark(header)
        for idx, update_item in enumerate(recent_updates, 1):
            message += format_update_line_markdown(update_item, idx)

        await update.message.reply_text(
            render_telegram_markdown(message),
            parse_mode="MarkdownV2",
            disable_web_page_preview=True,
        )
    else:
        # Parameter provided - filter by tag
        tag = args[0].lower()

        # Validate tag format
        if not all(c.isalnum() or c in "-_ " for c in tag):
            message = get_translation(language_code, "updates_invalid_tag")
            await update.message.reply_text(message)
            return

        # Filter updates by tag
        filtered_updates = filter_updates_by_tag(updates, tag)

        if filtered_updates:
            # Found updates for this tag
            display_name = LANGUAGE_NAME_MAP.get(language_code, language_code.upper())
            count = len(filtered_updates)
            showing = min(count, 10)
            header = get_translation(
                language_code,
                "updates_found_tag",
                display_name=display_name,
                count=count,
                tag=tag,
                showing=showing,
            )

            # Show up to 10 most recent filtered updates
            recent_filtered = filtered_updates[:10]

            # Build message with header and updates combined
            message = legacy_markdown_to_commonmark(header)
            for idx, update_item in enumerate(recent_filtered, 1):
                message += format_update_line_markdown(update_item, idx)

            await update.message.reply_text(
                render_telegram_markdown(message),
                parse_mode="MarkdownV2",
                disable_web_page_preview=True,
            )
        else:
            # No updates found - try to find similar tags (OS names)
            all_os_names = extract_os_names_from_updates(updates)
            similar_tags = find_similar_tags(
                tag, all_os_names, cutoff=FUZZY_CUTOFF_TAGS
            )

            if similar_tags:
                # Found similar tags - suggest them
                suggestions = ", ".join(f"`{t}`" for t in similar_tags[:3])
                message = get_translation(
                    language_code,
                    "updates_not_found_tag",
                    tag=tag,
                    suggestions=suggestions,
                )
                await update.message.reply_text(message, parse_mode="Markdown")
            else:
                # No similar tags found
                message = get_translation(
                    language_code, "updates_not_found_no_suggestions", tag=tag
                )
                await update.message.reply_text(message, parse_mode="Markdown")


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /language command. List available languages or show updates for a language.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    # Load available languages once
    language_urls = load_language_urls()

    # Get user's language preference
    chat_id = str(update.effective_chat.id)
    user_lang = get_user_language(chat_id)

    if not language_urls:
        message = get_translation(user_lang, "language_not_available")
        await update.message.reply_text(message)
        return

    # Get the language parameter if provided
    args = context.args if context.args else []

    if not args:
        # No parameter provided - list all available languages
        # Telegram has a 4096 character limit per message
        max_message_length = 4000  # Leave some margin for safety
        max_items_per_message = 100  # Split messages after 100 items

        # Build the list of available languages
        header = get_translation(user_lang, "language_list_header")
        footer = get_translation(
            user_lang, "language_list_footer", count=len(language_urls)
        )
        continuation_footer = "(continued...)"

        # Sort languages alphabetically by language code (xx-yy format)
        sorted_languages = sorted(language_urls.items(), key=lambda x: x[0])

        # Build messages, splitting if necessary
        messages = []
        # Accumulated content for current message (already bolded)
        accumulated_content = header
        current_lines = ""  # Current lines being added to message
        item_count = 0  # Counter for items in current message

        for idx, (lang_code, _) in enumerate(sorted_languages, 1):
            display_name = LANGUAGE_NAME_MAP.get(lang_code, lang_code.upper())
            # Format: number. `xx-yy` - Language/Country
            line = f"{idx}. `{lang_code}` - {display_name}\n"

            # Check if we need to split due to item count or message length
            test_message_continued = (
                accumulated_content + current_lines + line + continuation_footer
            )
            test_message_final = accumulated_content + current_lines + line + footer
            max_test_length = max(len(test_message_continued), len(test_message_final))

            # Split if: reached 100 items OR exceeds length (but not on first line)
            if item_count >= max_items_per_message or (
                max_test_length > max_message_length and current_lines != ""
            ):
                # Save current message with continuation footer and start a new one
                messages.append(
                    accumulated_content + current_lines + continuation_footer
                )
                accumulated_content = ""
                current_lines = line
                item_count = 1
            else:
                current_lines += line
                item_count += 1

        # Add footer to the last message and save it
        final_message = accumulated_content + current_lines + footer
        messages.append(final_message)

        # Send all messages
        for msg in messages:
            await update.message.reply_text(msg, parse_mode="Markdown")
    else:
        # Parameter provided - show updates for that language
        language_code = args[0].lower()

        # Validate language code format to prevent injection attacks
        # Only allow alphanumeric characters and hyphens
        if not all(c.isalnum() or c == "-" for c in language_code):
            message = get_translation(user_lang, "language_invalid_format")
            await update.message.reply_text(message, parse_mode="Markdown")
            return

        # Check if the language exists
        if language_code not in language_urls:
            display_name = LANGUAGE_NAME_MAP.get(language_code, language_code.upper())
            message = get_translation(
                user_lang,
                "language_not_found",
                language_code=language_code,
                display_name=display_name,
            )
            await update.message.reply_text(message, parse_mode="Markdown")
            return

        # Load and display updates for the language
        display_name = LANGUAGE_NAME_MAP.get(language_code, language_code.upper())

        # Save user's language preference
        subscriptions = load_subscriptions()

        if chat_id in subscriptions:
            # Update existing subscription's language
            subscriptions[chat_id]["language_code"] = language_code
            save_subscriptions(subscriptions)
            message = get_translation(
                language_code, "language_updated", display_name=display_name
            )
            await update.message.reply_text(message, parse_mode="Markdown")
        else:
            # User not subscribed, just show message without saving preference
            message = get_translation(
                language_code, "language_not_subscribed", display_name=display_name
            )
            await update.message.reply_text(message, parse_mode="Markdown")


def extract_command_from_message(message_text: str) -> str:
    """
    Extract command name from a Telegram message.

    Handles bot usernames and parameters properly.
    Examples:
        "/start" -> "start"
        "/updates@botname" -> "updates"
        "/language en-us" -> "language"

    Args:
        message_text: The message text starting with /

    Returns:
        The extracted command name (lowercase), or empty string if not a command
    """
    if not message_text or not message_text.startswith("/"):
        return ""

    # Remove the leading slash
    without_slash = message_text[1:]

    # Split by @ to remove bot username (e.g., "/start@botname" -> "start")
    without_username = without_slash.split("@")[0]

    # Split by space to remove parameters (e.g., "/updates ios" -> "updates")
    command = without_username.split()[0] if without_username else ""

    return command.lower()


async def handle_unknown_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle unknown commands with fuzzy matching.

    Suggests similar valid commands when a user types an invalid command.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message or not update.message.text:
        return

    # Extract the command from the message
    command = extract_command_from_message(update.message.text.strip())
    if not command:
        return

    # Get user's language preference
    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)

    # Try to find similar commands using the module-level constant
    similar_commands = difflib.get_close_matches(
        command, VALID_COMMANDS, n=1, cutoff=FUZZY_CUTOFF_COMMANDS
    )

    if similar_commands:
        # Found a similar command - suggest it
        suggestion = similar_commands[0]
        message = get_translation(
            lang_code,
            "unknown_command_with_suggestion",
            command=command,
            suggestion=suggestion,
        )
    else:
        # No similar command found
        message = get_translation(
            lang_code, "unknown_command_no_suggestion", command=command
        )

    await update.message.reply_text(message, parse_mode="Markdown")


async def handle_non_command_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle non-command messages.

    In private chats: send the about message.
    In groups/channels: ignore the message.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    chat_type = update.effective_chat.type

    # Only respond in private chats
    if chat_type == Chat.PRIVATE:
        await send_about_message(context, update.effective_chat.id)


async def chat_member_status_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle bot being added/removed from chats.

    Automatically removes subscription when bot is removed from a chat.
    Sends about message when bot is added to a group, channel, or supergroup.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.my_chat_member:
        return

    chat_id = str(update.my_chat_member.chat.id)
    chat_type = update.my_chat_member.chat.type
    old_status = update.my_chat_member.old_chat_member.status
    new_status = update.my_chat_member.new_chat_member.status

    # Bot was added to a group, channel, or supergroup
    if old_status in [ChatMember.LEFT, ChatMember.BANNED] and new_status in [
        ChatMember.MEMBER,
        ChatMember.ADMINISTRATOR,
    ]:
        if chat_type in SUPPORTED_GROUP_TYPES:
            logger.info(f"Bot added to {chat_type} {chat_id}, sending about message")
            await send_about_message(context, int(chat_id))

    # Bot was removed from chat (kicked or left)
    if old_status in [ChatMember.MEMBER, ChatMember.ADMINISTRATOR] and new_status in [
        ChatMember.LEFT,
        ChatMember.BANNED,
    ]:
        subscriptions = load_subscriptions()

        if chat_id in subscriptions:
            # Deactivate subscription (keep language preference)
            subscriptions[chat_id]["active"] = False
            save_subscriptions(subscriptions)
            logger.info(f"Bot removed from chat {chat_id}, subscription deactivated")


async def send_recent_updates_simple(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    language_code: str,
) -> None:
    """
    Send the 10 most recent updates (simplified version for proof of concept).

    This is a streamlined version that doesn't manage subscriptions,
    just displays the updates.

    Args:
        update: Telegram update object
        context: Callback context
        chat_id: Chat ID to send updates to
        language_code: Language code for updates (es-cl for proof of concept)
    """
    # Load updates for the language
    updates = load_updates_for_language(language_code)

    if not updates:
        message = get_translation(language_code, "no_updates")
        await context.bot.send_message(chat_id=int(chat_id), text=message)
        return

    # Get the 10 most recent updates
    recent_updates = updates[:10]

    # Build message with all updates (format: date - name - target)
    message = ""
    for idx, update_item in enumerate(recent_updates, 1):
        message += format_update_line_markdown(update_item, idx, date_first=True)

    await context.bot.send_message(
        chat_id=int(chat_id),
        text=render_telegram_markdown(message),
        parse_mode="MarkdownV2",
        disable_web_page_preview=True,
    )


async def send_recent_updates(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    language_code: str,
) -> None:
    """
    Send the 10 most recent updates to a new subscriber.

    Args:
        update: Telegram update object
        context: Callback context
        chat_id: Chat ID to send updates to
        language_code: Language code for updates
    """
    # Load updates for the language
    updates = load_updates_for_language(language_code)

    if not updates:
        message = get_translation(language_code, "no_updates")
        await context.bot.send_message(chat_id=int(chat_id), text=message)
        return

    # Get the 10 most recent updates
    recent_updates = updates[:10]

    # Send header message
    header = get_translation(
        language_code, "recent_updates_header", count=len(recent_updates)
    )

    # Format updates based on language
    base_lang = language_code.split("-")[0] if "-" in language_code else language_code

    if base_lang == "es":
        # Spanish format: one update per line (date - name - target)
        message = legacy_markdown_to_commonmark(header)
        for idx, update_item in enumerate(recent_updates, 1):
            message += format_update_line_markdown(update_item, idx, date_first=True)

        await context.bot.send_message(
            chat_id=int(chat_id),
            text=render_telegram_markdown(message),
            parse_mode="MarkdownV2",
            disable_web_page_preview=True,
        )
    else:
        # English format: detailed format with emojis (one message per update)
        await context.bot.send_message(
            chat_id=int(chat_id),
            text=render_telegram_markdown(legacy_markdown_to_commonmark(header)),
            parse_mode="MarkdownV2",
        )

        for idx, update_item in enumerate(recent_updates, 1):
            message = format_update_message(update_item, idx, language_code)
            await context.bot.send_message(
                chat_id=int(chat_id),
                text=render_telegram_markdown(message),
                parse_mode="MarkdownV2",
                disable_web_page_preview=True,
            )

    # Only advance the baseline after Telegram accepted the complete block. This
    # deliberately favors a possible retry over silently losing a notification.
    subscriptions = load_subscriptions()
    if chat_id in subscriptions and recent_updates:
        highest_id = max(u.get("id", 0) for u in recent_updates)
        subscriptions[chat_id]["last_update_id"] = highest_id
        subscriptions[chat_id]["last_update_signature"] = build_update_signature(
            recent_updates[0]
        )
        subscriptions[chat_id]["last_update_block_hash"] = register_update_block(
            language_code, updates
        )
        record_notified_block(subscriptions[chat_id], language_code, recent_updates)
        save_subscriptions(subscriptions)


def format_update_message(
    update_item: dict[str, Any], number: int = 0, language_code: str = "en"
) -> str:
    """
    Format an update item into a Telegram message.

    Args:
        update_item: Update dictionary with name, target, date, and optional url
        number: Optional number prefix for the update
        language_code: Language code for formatting

    Returns:
        Formatted message string
    """
    name = escape_commonmark_text(update_item.get("name", "Unknown"))
    target = escape_commonmark_text(update_item.get("target", "N/A"))
    date = escape_commonmark_text(update_item.get("date", "N/A"))
    url = update_item.get("url")

    # Get base language
    base_lang = language_code.split("-")[0] if "-" in language_code else language_code

    if base_lang == "es":
        # Spanish format: date - name - target (inline)
        prefix = f"{format_update_number(number)} " if number > 0 else ""
        if url:
            safe_url = quote(str(url), safe=":/?&=#%+,-._~")
            rendered_name = f"[{name}]({safe_url})"
            message = f"{prefix}{date} - {rendered_name} - {target}"
        else:
            message = f"{prefix}{date} - {name} - {target}"
    else:
        # English format: detailed with emojis
        if number > 0:
            message = f"{format_update_number(number)} **{name}**\n"
        else:
            message = f"**{name}**\n"

        message += get_translation(language_code, "update_format_target", target=target)
        message += get_translation(language_code, "update_format_date", date=date)

        if url:
            label = escape_commonmark_text(
                get_translation(language_code, "update_format_link")
            )
            safe_url = quote(str(url), safe=":/?&=#%+,-._~")
            message += f"[{label}]({safe_url})"

    return message


async def version_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /version command. Report the currently running bot version.

    When called with the ``verbose`` argument (``/version verbose``), also
    shows the release notes for the latest version and a link to the full
    changelog on GitHub.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message:
        return

    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)
    version = load_config_version()

    args = context.args if context.args else []
    verbose = bool(args) and args[0].lower() == "verbose"

    if not verbose:
        message = get_translation(lang_code, "version_message", version=version)
        await update.message.reply_text(message, parse_mode="Markdown")
        return

    # Verbose mode: show version header + latest changelog + GitHub link
    header = get_translation(lang_code, "version_message", version=version)
    changelog_body = parse_latest_changelog_entry()
    link_label = get_translation(lang_code, "version_verbose_link")

    changelog_url = "https://github.com/Geek-MD/CrazyOnes/blob/main/CHANGELOG.md"
    link_line = f"[{link_label}]({changelog_url})"

    if changelog_body:
        message = f"{header}\n\n{changelog_body}\n\n{link_line}"
    else:
        message = f"{header}\n\n{link_line}"

    await update.message.reply_text(
        message, parse_mode="Markdown", disable_web_page_preview=False
    )


def _run_rebuild(locales: set[str] | None = None) -> None:
    """
    Refresh the language catalog and force a full scrape.
    """
    try:
        from .monitor_apple_updates import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
            load_language_urls as monitor_load_language_urls,
            scan_languages,
        )
        from .scrape_apple_updates import main as scrape_main  # type: ignore[import-not-found,no-redef]
    except ImportError:
        from monitor_apple_updates import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
            load_language_urls as monitor_load_language_urls,
            scan_languages,
        )
        from scrape_apple_updates import main as scrape_main  # type: ignore[import-not-found,no-redef]

    if locales is None:
        scrape_main()

    # Step 2: Force a fresh download and parse for every locale.
    language_urls = monitor_load_language_urls()
    if locales is not None:
        language_urls = {
            code: url for code, url in language_urls.items() if code in locales
        }
    failed = scan_languages(language_urls, force=True)
    if failed:
        raise RuntimeError(f"Failed to rebuild {failed} language page(s)")


async def rebuild_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle /rebuild command. Force a full refresh of security updates.

    This command is exclusive to the configured administrator. It forces a
    full re-scrape of the Apple Updates pages and refreshes the SQLite catalog.
    Non-admin users receive the standard
    unknown-command response so that the command's existence is not revealed.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message or not update.effective_user:
        return

    if not is_admin(update.effective_user.id):
        # Treat as unknown command for non-admin users
        await handle_unknown_command(update, context)
        return

    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)
    args = context.args or []
    if len(args) > 1:
        await update.message.reply_text(get_translation(lang_code, "rebuild_usage"))
        return
    locales: set[str] | None = None
    if args:
        target = args[0].lower()
        rows = await asyncio.to_thread(database.load_scrape_status)
        if target == "failed":
            locales = {row["code"] for row in rows if row["consecutive_failures"] > 0}
            if not locales:
                await update.message.reply_text(
                    get_translation(lang_code, "scrape_no_failures")
                )
                return
        elif any(row["code"] == target for row in rows):
            locales = {target}
        else:
            await update.message.reply_text(
                get_translation(lang_code, "scrape_unknown_locale")
            )
            return

    await update.message.reply_text(
        get_translation(lang_code, "rebuild_started"), parse_mode="Markdown"
    )

    try:
        with resource_monitor.BOT.phase("scraping"):
            await asyncio.to_thread(_run_rebuild, locales)
        await update.message.reply_text(
            get_translation(lang_code, "rebuild_success"), parse_mode="Markdown"
        )
        logger.info("Rebuild completed successfully")
    except Exception as e:
        logger.error(f"Rebuild failed: {e}", exc_info=True)
        await update.message.reply_text(
            get_translation(lang_code, "rebuild_error"), parse_mode="Markdown"
        )


def _resource_value(value: float | None, unit: str) -> str:
    return f"{value:.1f}{unit}" if value is not None else "—"


def format_resource_alert(
    lang: str, readings: dict[str, Any], pending: list[str]
) -> str:
    lines = [get_translation(lang, "stat_alert_title")]
    for kind in pending:
        lines.append(
            get_translation(
                lang,
                f"stat_alert_{kind}",
                host_cpu=_resource_value(readings.get("host_cpu"), "%"),
                app_cpu=_resource_value(readings.get("app_cpu"), "%"),
                memory=_resource_value(readings.get("memory_available"), "%"),
            )
        )
    return "\n".join(lines)


def format_resource_status(
    lang: str, state: dict[str, dict[str, Any]], now: float
) -> str:
    lines = [get_translation(lang, "stat_title")]
    readings = resource_monitor.pressure_readings(state, now)
    if readings:
        lines.append(
            get_translation(
                lang,
                "stat_host",
                host_cpu=_resource_value(readings.get("host_cpu"), "%"),
                app_cpu=_resource_value(readings.get("app_cpu"), "%"),
                memory=_resource_value(readings.get("memory_available"), "%"),
            )
        )
    for service in ("monitor", "bot"):
        snapshot = state.get(service)
        lines.append("\n" + get_translation(lang, f"stat_{service}"))
        if not snapshot:
            lines.append(get_translation(lang, "stat_no_sample"))
            continue
        is_fresh = resource_monitor.fresh_snapshot(snapshot, now)
        stamp = datetime.fromtimestamp(snapshot["sampled_at"], timezone.utc)
        lines.append(
            get_translation(
                lang, "stat_sample", timestamp=stamp.strftime("%Y-%m-%d %H:%M:%S UTC")
            )
        )
        if not is_fresh:
            lines.append(get_translation(lang, "stat_stale"))
        lines.append(
            get_translation(
                lang,
                "stat_memory",
                rss=_resource_value(snapshot.get("rss_mib"), " MiB"),
                peak=_resource_value(snapshot.get("peak_mib"), " MiB"),
            )
        )
        for phase, summary in snapshot["phases"].items():
            active = is_fresh and phase == snapshot["phase"]
            name = " + ".join(
                get_translation(lang, f"stat_phase_{part}") for part in phase.split("+")
            )
            if active:
                name = get_translation(lang, "stat_phase_active", phase=name)
            lines.append(
                get_translation(
                    lang,
                    "stat_phase_summary",
                    phase=name,
                    cpu=_resource_value(summary.get("cpu_pct"), "%"),
                    peak=_resource_value(summary.get("peak_mib"), " MiB"),
                    duration=_resource_value(summary.get("seconds"), " s"),
                )
            )
    return "\n".join(lines)


async def stat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat, user, message = update.effective_chat, update.effective_user, update.message
    if not chat or not user or not message:
        return
    if not is_admin(user.id):
        await handle_unknown_command(update, context)
        return
    lang = await asyncio.to_thread(get_user_language, str(user.id))
    if chat.type != Chat.PRIVATE:
        await message.reply_text(get_translation(lang, "stat_private"))
        return
    args = context.args or []
    if args:
        if args[0].lower() != "locales" or len(args) > 2:
            await message.reply_text(get_translation(lang, "stat_usage"))
            return
        rows = await asyncio.to_thread(database.load_scrape_status)
        code = args[1].lower() if len(args) == 2 else None
        await message.reply_text(format_scrape_status(lang, rows, code))
        return
    state = await asyncio.to_thread(database.load_resource_state)
    await message.reply_text(format_resource_status(lang, state, time.time()))


def format_scrape_status(
    lang: str, rows: list[dict[str, Any]], code: str | None
) -> str:
    lines = [get_translation(lang, "scrape_status_title")]
    if code is not None:
        selected = [row for row in rows if row["code"] == code]
        if not selected:
            return get_translation(lang, "scrape_unknown_locale")
    else:
        failures = [row for row in rows if row["consecutive_failures"] > 0]
        lines.append(
            get_translation(
                lang, "scrape_status_summary", total=len(rows), failures=len(failures)
            )
        )
        selected = failures[:10]
    for row in selected:
        outcome = row["outcome"] or "unknown"
        if not outcome.startswith("HTTP "):
            outcome = get_translation(lang, f"scrape_outcome_{outcome}")
        lines.append(
            get_translation(
                lang,
                "scrape_status_locale",
                code=row["code"],
                outcome=outcome,
                failures=row["consecutive_failures"],
                attempted=row["last_attempt_at"] or "—",
                success=row["last_success_at"] or "—",
            )
        )
    if code is None and len(failures) > len(selected):
        lines.append(
            get_translation(
                lang, "scrape_status_more", count=len(failures) - len(selected)
            )
        )
    return "\n".join(lines)


async def subscribers_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """
    Handle /subscribers command. Report subscriber counts to the administrator.

    Displays the total number of active subscribers and a breakdown by chat
    type (individual users, channels, and groups).  Non-admin users receive
    the standard unknown-command response so the command is not disclosed.

    Args:
        update: Telegram update object
        context: Callback context
    """
    if not update.effective_chat or not update.message or not update.effective_user:
        return

    if not is_admin(update.effective_user.id):
        await handle_unknown_command(update, context)
        return

    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)

    counts = count_subscribers()

    report = (
        get_translation(lang_code, "subscribers_title")
        + get_translation(lang_code, "subscribers_active_total", total=counts["total"])
        + get_translation(lang_code, "subscribers_breakdown")
        + get_translation(lang_code, "subscribers_users", users=counts["users"])
        + get_translation(
            lang_code, "subscribers_channels", channels=counts["channels"]
        )
        + get_translation(lang_code, "subscribers_groups", groups=counts["groups"])
    )

    await update.message.reply_text(report, parse_mode="Markdown")


def _stored_chat_name(chat_id: str, subscription: dict[str, Any]) -> str:
    """Return the best locally stored display name for a subscription."""
    username = subscription.get("chat_username")
    if isinstance(username, str) and username:
        return f"@{username.lstrip('@')}"
    name = subscription.get("chat_name")
    if isinstance(name, str) and name:
        return name
    return chat_id


async def _resolve_chat_name(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: str,
    subscription: dict[str, Any],
) -> str:
    """Resolve a subscriber name from storage, refreshing it from Telegram."""
    stored_name = _stored_chat_name(chat_id, subscription)
    try:
        chat = await context.bot.get_chat(int(chat_id))
    except Exception as exc:
        logger.warning("Could not resolve subscriber chat %s: %s", chat_id, exc)
        return stored_name

    username = getattr(chat, "username", None)
    title = getattr(chat, "title", None)
    full_name = getattr(chat, "full_name", None)
    if username:
        return f"@{str(username).lstrip('@')}"
    return str(title or full_name or stored_name)


async def _send_plain_report(update: Update, header: str, lines: list[str]) -> None:
    """Send a plain-text report split below Telegram's message limit."""
    if not update.message:
        return
    message = header
    for line in lines:
        candidate = f"{message}{line}\n"
        if len(candidate) > 4000 and message != header:
            await update.message.reply_text(message.rstrip())
            message = f"{header}{line}\n"
        else:
            message = candidate
    await update.message.reply_text(message.rstrip())


async def hash_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show update hashes and subscriber delivery hashes to the administrator."""
    if not update.effective_chat or not update.message or not update.effective_user:
        return

    if not is_admin(update.effective_user.id):
        await handle_unknown_command(update, context)
        return

    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)
    args = context.args if context.args else []

    if not args:
        updates = load_updates_for_language(lang_code)
        if not updates:
            await update.message.reply_text(
                get_translation(lang_code, "updates_no_updates")
            )
            return

        display_name = LANGUAGE_NAME_MAP.get(lang_code, lang_code.upper())
        header = get_translation(
            lang_code, "hash_updates_header", display_name=display_name
        )
        lines = []
        for index, update_item in enumerate(updates[:10], 1):
            name = update_item.get("name", "Unknown")
            target = update_item.get("target", "N/A")
            date = update_item.get("date", "N/A")
            lines.append(
                f"{index}. {name} - {target} - {date}\n"
                f"SHA-256: {build_update_hash(update_item)}"
            )
        await _send_plain_report(update, header, lines)
        return

    subscriptions = load_subscriptions()
    active_subscriptions = {
        subscriber_id: data
        for subscriber_id, data in subscriptions.items()
        if data.get("active", False)
    }

    requested = " ".join(args).strip()
    if requested.casefold() == "subscribers":
        lines = []
        subscriptions_changed = False
        for subscriber_id, subscription in active_subscriptions.items():
            name = await _resolve_chat_name(context, subscriber_id, subscription)
            resolved_hash = get_subscription_last_update_hash(subscription)
            if resolved_hash and not subscription.get("last_notified_update_hash"):
                subscription["last_notified_update_hash"] = resolved_hash
                subscriptions_changed = True
            last_hash = resolved_hash or get_translation(
                lang_code, "hash_not_available"
            )
            lines.append(f"{name} — {last_hash}")
        if subscriptions_changed:
            save_subscriptions(subscriptions)
        lines.sort(key=str.casefold)
        await _send_plain_report(
            update, get_translation(lang_code, "hash_subscribers_header"), lines
        )
        return

    normalized_requested = requested.lstrip("@").casefold()
    match: tuple[str, dict[str, Any], str] | None = None
    for subscriber_id, subscription in active_subscriptions.items():
        name = await _resolve_chat_name(context, subscriber_id, subscription)
        candidates = {
            subscriber_id.casefold(),
            name.lstrip("@").casefold(),
            str(subscription.get("chat_name", "")).casefold(),
            str(subscription.get("chat_username", "")).lstrip("@").casefold(),
        }
        if normalized_requested in candidates:
            match = (subscriber_id, subscription, name)
            break

    if not match:
        await update.message.reply_text(
            get_translation(lang_code, "hash_subscriber_not_found", name=requested)
        )
        return

    _, subscription, name = match
    resolved_hash = get_subscription_last_update_hash(subscription)
    if resolved_hash and not subscription.get("last_notified_update_hash"):
        subscription["last_notified_update_hash"] = resolved_hash
        save_subscriptions(subscriptions)
    last_hash = resolved_hash or get_translation(lang_code, "hash_not_available")
    await _send_plain_report(
        update,
        get_translation(lang_code, "hash_subscriber_header"),
        [f"{name} — {last_hash}"],
    )


async def force_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Force pending deliveries or set the latest hash for subscribers."""
    if not update.effective_chat or not update.message or not update.effective_user:
        return

    if not is_admin(update.effective_user.id):
        await handle_unknown_command(update, context)
        return

    chat_id = str(update.effective_chat.id)
    lang_code = get_user_language(chat_id)
    args = context.args if context.args else []
    if len(args) == 1 and args[0].casefold() == "updates":
        subscriptions = load_subscriptions()
        updated_languages = sorted(
            {
                str(subscription.get("language_code") or DEFAULT_LANGUAGE)
                for subscription in subscriptions.values()
                if subscription.get("active", False)
            }
        )
        if not updated_languages:
            await update.message.reply_text(
                get_translation(lang_code, "force_updates_no_subscribers")
            )
            return

        # Import here to avoid the module-level cycle: bot_service reuses the
        # subscription and update helpers defined in this module.
        from .bot_service import force_pending_updates_to_subscribers

        report = await force_pending_updates_to_subscribers(
            context.application, updated_languages
        )
        result_key = (
            "force_updates_success"
            if report.completed
            else "force_updates_partial_failure"
        )
        await update.message.reply_text(
            get_translation(
                lang_code,
                result_key,
                notified=report.notified,
                up_to_date=report.up_to_date,
                recovered=report.recovered,
                failed=report.failed,
                skipped=report.skipped,
            )
        )
        logger.info(
            "Forced pending delivery for %d language(s): "
            "notified=%d up_to_date=%d recovered=%d failed=%d skipped=%d",
            len(updated_languages),
            report.notified,
            report.up_to_date,
            report.recovered,
            report.failed,
            report.skipped,
        )
        return

    if len(args) < 2:
        await update.message.reply_text(get_translation(lang_code, "force_usage"))
        return

    requested = " ".join(args[:-1]).strip()
    requested_hash = args[-1]
    normalized_hash = requested_hash.strip().casefold()
    update_item = find_update_by_hash(normalized_hash)
    if update_item is None:
        await update.message.reply_text(
            get_translation(lang_code, "force_hash_not_found", hash=requested_hash)
        )
        return

    subscriptions = load_subscriptions()
    active_subscriptions = {
        subscriber_id: data
        for subscriber_id, data in subscriptions.items()
        if data.get("active", False)
    }

    targets: list[tuple[str, dict[str, Any], str]] = []
    if requested.casefold() == "all":
        for subscriber_id, subscription in active_subscriptions.items():
            name = await _resolve_chat_name(context, subscriber_id, subscription)
            targets.append((subscriber_id, subscription, name))
    else:
        normalized_requested = requested.lstrip("@").casefold()
        for subscriber_id, subscription in active_subscriptions.items():
            name = await _resolve_chat_name(context, subscriber_id, subscription)
            candidates = {
                subscriber_id.casefold(),
                name.lstrip("@").casefold(),
                str(subscription.get("chat_name", "")).casefold(),
                str(subscription.get("chat_username", "")).lstrip("@").casefold(),
            }
            if normalized_requested in candidates:
                targets.append((subscriber_id, subscription, name))
                break

    if not targets:
        await update.message.reply_text(
            get_translation(lang_code, "force_subscriber_not_found", name=requested)
        )
        return

    signature = build_update_signature(update_item)
    forced_at = utc_now_isoformat()
    for _, subscription, _ in targets:
        subscription["last_notified_update_hash"] = normalized_hash
        subscription["last_notified_update_signature"] = signature
        subscription["last_notified_at"] = forced_at
        subscription["last_update_signature"] = signature
        # Block-based detection takes precedence over the individual marker.
        # Removing it makes the forced signature effective on the next check.
        subscription.pop("last_update_block_hash", None)

    save_subscriptions(subscriptions)
    await update.message.reply_text(
        get_translation(
            lang_code,
            "force_success",
            count=len(targets),
            hash=normalized_hash,
        )
    )
    logger.info(
        "Forced update hash %s for %d active subscription(s)",
        normalized_hash,
        len(targets),
    )


async def send_version_notifications(
    application: Application,  # type: ignore[type-arg]
    version: str,
) -> None:
    """
    Send a version-announcement notification to all active subscribers.

    This is called once on bot startup when a new version is detected.
    Each subscriber receives the message in their registered language.

    Args:
        application: The Telegram application instance
        version: The new version string to announce
    """
    subscriptions = load_subscriptions()

    if not subscriptions:
        logger.info("No subscriptions found; skipping version notifications")
        return

    notification_count = 0

    for chat_id, subscription_data in subscriptions.items():
        if not subscription_data.get("active", False):
            continue

        language_code = str(subscription_data.get("language_code") or DEFAULT_LANGUAGE)

        try:
            header = get_translation(
                language_code, "version_notification_header", version=version
            )
            changes = get_translation(language_code, "version_changes")
            body = get_translation(
                language_code, "version_notification_body", changes=changes
            )
            message = f"{header}\n{body}"

            await application.bot.send_message(
                chat_id=int(chat_id),
                text=message,
                parse_mode="Markdown",
            )
            notification_count += 1
        except Exception as e:
            logger.error(f"Error sending version notification to {chat_id}: {e}")

    logger.info(
        f"Sent version {version} notifications to {notification_count} subscribers"
    )


def create_application(token: str) -> Application:  # type: ignore[type-arg]
    """
    Create and configure the Telegram bot application.

    Args:
        token: Telegram bot token

    Returns:
        Configured Application instance
    """
    # Create application
    application = Application.builder().token(token).build()

    # Add command handlers (these are processed before MessageHandlers)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("stop", stop_command))
    application.add_handler(CommandHandler("updates", updates_command))
    application.add_handler(CommandHandler("language", language_command))
    application.add_handler(CommandHandler("about", about_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("version", version_command))
    application.add_handler(CommandHandler("rebuild", rebuild_command))
    application.add_handler(CommandHandler("stat", stat_command))
    application.add_handler(CommandHandler("subscribers", subscribers_command))
    application.add_handler(CommandHandler("hash", hash_command))
    application.add_handler(CommandHandler("force", force_command))

    # Add callback query handler for language selection
    application.add_handler(CallbackQueryHandler(language_selection_callback))

    # Add chat member handler to detect bot removal and addition
    application.add_handler(
        ChatMemberHandler(chat_member_status_handler, ChatMemberHandler.MY_CHAT_MEMBER)
    )

    # Add handler for unknown commands
    # Note: This is added AFTER specific CommandHandlers, so valid commands
    # are handled first. This catches any commands that weren't matched above.
    application.add_handler(MessageHandler(filters.COMMAND, handle_unknown_command))

    # Add handler for non-command messages (must be last to not override commands)
    # This will respond to any text message that is not a command
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_non_command_message)
    )

    return application
