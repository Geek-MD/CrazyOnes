#!/usr/bin/env python3
"""
Utility functions shared across the Apple Updates scraping modules.
"""

import json
import logging
import re
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

try:
    from . import database
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]

logger = logging.getLogger(__name__)


def peak_rss_mib() -> str:
    """Return the process peak resident memory on Linux and macOS."""
    if sys.platform not in ("linux", "darwin"):
        return "unavailable"
    import resource

    divisor = 1024**2 if sys.platform == "darwin" else 1024
    return f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / divisor:.1f}"


def create_scraping_error_trigger(
    project_root: Path,
    source: str,
    message: str,
    context: dict[str, str] | None = None,
    trigger_file: str = "data/scraping_errors_trigger.json",
) -> None:
    """Create or append a trigger file so the bot can notify the admin.

    Args:
        project_root: Repository root used to resolve the trigger file path.
        source: Scraper module or stage that reported the error.
        message: Human-readable scraping error description.
        context: Optional metadata to help diagnose the failure.
        trigger_file: Path to the trigger JSON file, relative to project_root.
    """
    if trigger_file == "data/scraping_errors_trigger.json":
        database.add_scraping_error(source, message, context or {})
        return
    trigger_path = project_root / trigger_file
    trigger_path.parent.mkdir(parents=True, exist_ok=True)

    error_entry: dict[str, object] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "message": message,
        "context": context or {},
    }

    trigger_data: dict[str, list[dict[str, object]]] = {"errors": []}
    if trigger_path.exists():
        try:
            with open(trigger_path, encoding="utf-8") as f:
                loaded_data = json.load(f)
            if isinstance(loaded_data, dict) and isinstance(
                loaded_data.get("errors"), list
            ):
                trigger_data = loaded_data
        except (OSError, json.JSONDecodeError):
            trigger_data = {"errors": []}

    trigger_data["errors"].append(error_entry)

    with open(trigger_path, "w", encoding="utf-8") as f:
        json.dump(trigger_data, f, indent=2, ensure_ascii=False)


def get_user_agent_headers() -> dict[str, str]:
    """
    Get HTTP headers with proper User-Agent for Apple requests.

    Returns:
        Dictionary with User-Agent header to avoid being blocked by Apple's servers
    """
    return {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }


def fetch_apple_page(
    url: str,
    session: requests.Session,
    *,
    validators: dict[str, str] | None = None,
    count_attempt: Callable[[], None] | None = None,
) -> requests.Response:
    """Download a page with bounded retries and keep final HTTP diagnostics."""
    started = time.monotonic()
    for attempt in (1, 2, 3):
        delay: float = 2**attempt
        try:
            if count_attempt is not None:
                count_attempt()
            with session.get(
                url,
                headers=get_user_agent_headers() | (validators or {}),
                timeout=(5, 30),
            ) as response:
                status = response.status_code
                if status < 400:
                    logger.debug("Fetched %s in %.2fs", url, time.monotonic() - started)
                    return response

                # Some regional URLs return a transient 400. Try once more,
                # then leave the URL eligible for the next monitoring cycle.
                retryable = (
                    (status == 400 and attempt == 1)
                    or status in (408, 429)
                    or 500 <= status < 600
                )
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        seconds = (
                            int(retry_after)
                            if retry_after.isdigit()
                            else (
                                parsedate_to_datetime(retry_after)
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                        )
                        delay = max(delay, seconds)
                    except (ValueError, TypeError, OverflowError):
                        pass
                if not retryable or attempt == 3 or delay > 30:
                    logger.warning(
                        "Apple HTTP %d after %d attempt(s), url=%s, final=%s, "
                        "redirects=%s, retry_after=%r, response=%r",
                        status,
                        attempt,
                        url,
                        response.url,
                        [item.status_code for item in response.history],
                        retry_after,
                        " ".join(response.text[:240].split()),
                    )
                    response.raise_for_status()
        except (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ) as error:
            if attempt == 3 or isinstance(error, requests.exceptions.SSLError):
                raise
        logger.info("Retrying %s after %.0fs (attempt %d)", url, delay, attempt)
        time.sleep(delay)
    raise RuntimeError(f"HTTP retry loop exited unexpectedly for {url}")


def parse_date_to_iso(date_str: str) -> str:
    """
    Parse date string from various language formats to ISO 8601 format (YYYY-MM-DD).

    Supports multiple date formats across different languages including:
    - English: "11 Dec 2023", "December 11, 2023"
    - Spanish: "09 de enero de 2024", "11 dic 2023"
    - French: "11 déc. 2023", "11 décembre 2023"
    - German: "11. Dez. 2023", "11. Dezember 2023"
    - And many other language formats

    Args:
        date_str: Date string in various formats

    Returns:
        ISO 8601 formatted date string (YYYY-MM-DD) or original string if parsing fails
    """
    # Month name mappings for various languages
    month_mappings = {
        # English
        "jan": 1,
        "january": 1,
        "feb": 2,
        "february": 2,
        "mar": 3,
        "march": 3,
        "apr": 4,
        "april": 4,
        "may": 5,
        "jun": 6,
        "june": 6,
        "jul": 7,
        "july": 7,
        "aug": 8,
        "august": 8,
        "sep": 9,
        "sept": 9,
        "september": 9,
        "oct": 10,
        "october": 10,
        "nov": 11,
        "november": 11,
        "dec": 12,
        "december": 12,
        # Spanish
        "enero": 1,
        "ene": 1,
        "febrero": 2,
        "marzo": 3,
        "abril": 4,
        "abr": 4,
        "mayo": 5,
        "junio": 6,
        "julio": 7,
        "agosto": 8,
        "ago": 8,
        "septiembre": 9,
        "octubre": 10,
        "noviembre": 11,
        "diciembre": 12,
        "dic": 12,
        # French
        "janvier": 1,
        "janv": 1,
        "février": 2,
        "févr": 2,
        "fev": 2,
        "fevr": 2,
        "mars": 3,
        "avril": 4,
        "avr": 4,
        "mai": 5,
        "juin": 6,
        "juillet": 7,
        "juil": 7,
        "août": 8,
        "aout": 8,
        "septembre": 9,
        "octobre": 10,
        "novembre": 11,
        "décembre": 12,
        "decembre": 12,
        "déc": 12,
        # German
        "januar": 1,
        "jänner": 1,
        "februar": 2,
        "märz": 3,
        "marz": 3,
        "mrz": 3,
        "mär": 3,
        "juni": 6,
        "juli": 7,
        "oktober": 10,
        "okt": 10,
        "dezember": 12,
        "dez": 12,
        # Italian
        "gennaio": 1,
        "gen": 1,
        "febbraio": 2,
        "aprile": 4,
        "maggio": 5,
        "mag": 5,
        "giugno": 6,
        "giu": 6,
        "luglio": 7,
        "lug": 7,
        "settembre": 9,
        "set": 9,
        "ottobre": 10,
        "ott": 10,
        # Portuguese
        "janeiro": 1,
        "fevereiro": 2,
        "março": 3,
        "marco": 3,
        "maio": 5,
        "junho": 6,
        "julho": 7,
        "setembro": 9,
        # Dutch
        "januari": 1,
        "februari": 2,
        "maart": 3,
        "mrt": 3,
        "mei": 5,
        "augustus": 8,
        # Russian
        "января": 1,
        "янв": 1,
        "февраля": 2,
        "фев": 2,
        "марта": 3,
        "мар": 3,
        "апреля": 4,
        "апр": 4,
        "мая": 5,
        "июня": 6,
        "июн": 6,
        "июля": 7,
        "июл": 7,
        "августа": 8,
        "авг": 8,
        "сентября": 9,
        "сен": 9,
        "октября": 10,
        "окт": 10,
        "ноября": 11,
        "ноя": 11,
        "декабря": 12,
        "дек": 12,
    }

    # Clean the date string
    date_clean = date_str.strip().lower()

    # Try to parse numeric dates first (YYYY-MM-DD, DD/MM/YYYY, etc.)
    # Format: YYYY-MM-DD
    match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", date_clean)
    if match:
        return date_str.strip()  # Already in ISO format

    # Format: DD/MM/YYYY or DD-MM-YYYY
    match = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", date_clean)
    if match:
        day, month, year = match.groups()
        return f"{year}-{int(month):02d}-{int(day):02d}"

    # Remove common punctuation and words like "de", "of", etc.
    date_clean = re.sub(r"\bde\b|\bof\b|\.|,", " ", date_clean)
    date_clean = re.sub(r"\s+", " ", date_clean).strip()

    # Try to extract day, month name, and year
    # Pattern: "DD month YYYY" or "month DD YYYY"
    parts = date_clean.split()

    day = None
    month = None
    year = None

    for part in parts:
        # Check if it's a year (4 digits)
        if re.match(r"^\d{4}$", part):
            year = int(part)
        # Check if it's a day (1-2 digits, possibly with trailing period)
        elif re.match(r"^\d{1,2}\.?$", part):
            day = int(part.rstrip("."))
        # Check if it's a month name
        else:
            part_clean = part.rstrip(".")
            if part_clean in month_mappings:
                month = month_mappings[part_clean]

    # If we successfully extracted all parts, format as ISO date
    if day is not None and month is not None and year is not None:
        try:
            # Validate the date
            datetime(year, month, day)
            return f"{year}-{month:02d}-{day:02d}"
        except ValueError:
            # Invalid date, return original
            pass

    # If parsing failed, return the original string
    return date_str
