#!/usr/bin/env python3
"""
Fetch localized Apple security tables and keep their last valid contents.

Conditional HTTP requests avoid downloading and parsing unchanged pages when
validators are available. A hash of the normalized table detects changes in
fresh HTML. New tables and their notification jobs are committed together.
"""

import hashlib
import json
import logging
import os
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag

try:
    from . import database
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]

try:
    # Try relative import (when used as a module)
    from .utils import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
        create_scraping_error_trigger as create_error_trigger,
        fetch_apple_page,
        peak_rss_mib,
        parse_date_to_iso,
    )
except ImportError:
    # Fall back to absolute import (when run directly)
    from utils import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
        create_scraping_error_trigger as create_error_trigger,
        fetch_apple_page,
        peak_rss_mib,
        parse_date_to_iso,
    )

logger = logging.getLogger(__name__)
MAX_DOWNLOADS = 4
MAX_SCAN_SPREAD_SECONDS = 600


def get_project_root() -> Path:
    """
    Get the project root directory.

    Returns the parent directory of the scripts directory, which should be
    the project root. This allows scripts to be run from any directory.

    Returns:
        Path object pointing to the project root
    """
    # Get the directory where this script is located
    scripts_dir = Path(__file__).resolve().parent
    # Go up one level to get the project root
    return scripts_dir.parent


def load_language_urls(file_path: str = "data/language_urls.json") -> dict[str, str]:
    """
    Load language URLs from JSON file.

    Args:
        file_path: Path to the language URLs JSON file (relative to project root)

    Returns:
        Dictionary mapping language codes to URLs

    Raises:
        FileNotFoundError: If the language URLs file doesn't exist
    """
    if file_path == "data/language_urls.json":
        return database.load_languages()
    # Resolve path relative to project root
    path = get_project_root() / file_path
    if not path.exists():
        raise FileNotFoundError(f"Language URLs file not found: {file_path}")

    with open(path, encoding="utf-8") as f:
        data: dict[str, str] = json.load(f)
        return data


def load_tracking_data(
    tracking_file: str = "data/updates_tracking.json",
) -> dict[str, dict[str, str]]:
    """
    Load tracking data for language URLs and their content hashes.

    Args:
        tracking_file: Path to the tracking JSON file (relative to project root)

    Returns:
        Dictionary with language codes as keys and tracking info (url, hash) as values
    """
    if tracking_file == "data/updates_tracking.json":
        return database.load_tracking()
    # Resolve path relative to project root
    path = get_project_root() / tracking_file
    if not path.exists():
        return {}

    with open(path, encoding="utf-8") as f:
        data: dict[str, dict[str, str]] = json.load(f)
        return data


def save_tracking_data(
    tracking_data: dict[str, dict[str, str]],
    tracking_file: str = "data/updates_tracking.json",
) -> None:
    """
    Save tracking data for language URLs and their content hashes.

    Tracking data is sorted alphabetically by language code.

    Args:
        tracking_data: Dictionary with language codes and tracking info
        tracking_file: Path to the tracking JSON file (relative to project root)
    """
    if tracking_file == "data/updates_tracking.json":
        database.save_tracking(tracking_data)
        return
    # Resolve path relative to project root
    path = get_project_root() / tracking_file
    with open(path, "w", encoding="utf-8") as f:
        json.dump(tracking_data, f, indent=2, ensure_ascii=False, sort_keys=True)


def compute_content_hash(content: str) -> str:
    """
    Compute SHA256 hash of content for change detection.

    Args:
        content: Content to hash

    Returns:
        Hexadecimal hash string
    """
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def compute_updates_hash(updates: list[dict[str, Any]]) -> str:
    """Compute a stable hash from only the extracted security-updates table."""
    canonical_table = json.dumps(
        updates, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return compute_content_hash(canonical_table)


def extract_security_updates_table(
    html_content: str, base_url: str
) -> list[dict[str, Any]]:
    """
    Extract security updates table from HTML content.

    Looks for the security updates table by finding a div with class
    "table-wrapper gb-table" which contains the updates table.
    This is a language-agnostic approach that works for all language versions.

    Args:
        html_content: HTML content to parse
        base_url: Base URL for resolving relative links

    Returns:
        List of dictionaries with 'id', 'name', 'url', 'target', and 'date' keys.
        Date is in ISO 8601 format (YYYY-MM-DD) and each entry has an ascending id.
    """
    soup = BeautifulSoup(html_content, "lxml")
    updates: list[dict[str, Any]] = []

    # Strategy 1: Find div with class "table-wrapper gb-table" and get the table inside
    table_wrapper = soup.find("div", class_="table-wrapper gb-table")
    table = None

    if table_wrapper:
        table = table_wrapper.find("table")

    # Strategy 2 (fallback): If no table-wrapper found, try finding
    # table with specific classes
    if not table:
        table = soup.find("table", class_="gb-table")

    # Strategy 3 (fallback): Look for h2 with class gb-header and get next table
    if not table:
        h2_elements = soup.find_all("h2", class_="gb-header")
        target_h2: Tag | None = None

        for h2 in h2_elements:
            h2_text = h2.get_text().lower()
            # Check for security/actualiz/mise/aggiorn/sicherheit keywords
            # in various languages
            if (
                "security" in h2_text
                or "actualiz" in h2_text
                or "mise" in h2_text
                or "aggiorn" in h2_text
                or "sicherheit" in h2_text
                or "セキュリティ" in h2_text
                or "güvenlik" in h2_text
                or "безопасн" in h2_text
                or "安全" in h2_text
            ):
                target_h2 = h2
                break

        # If no header found, look for any h2 with class gb-header
        if not target_h2 and h2_elements:
            target_h2 = h2_elements[0]

        if target_h2:
            table = target_h2.find_next("table")

    if not table:
        return updates

    # Get all rows, skip the header row (first row with th elements)
    rows = table.find_all("tr")  # type: ignore[union-attr]

    # Track the current ID (ascending from 1)
    current_id = 1

    for row in rows:
        # Skip header rows (rows with th elements)
        if row.find("th"):
            continue

        cols = row.find_all("td")
        if len(cols) < 3:
            continue

        # Extract data from the three columns
        # Column 0: Name (and URL if available)
        name_col = cols[0]
        url = None
        link = name_col.find("a")
        if link:
            name = link.get_text(strip=True)
        else:
            # Some rows without links include extra helper/CVE text in the same cell.
            # Use only the first visible text fragment as the update name.
            name = next(name_col.stripped_strings, "")

        if link and link.get("href"):
            url = str(link["href"])
            # Convert relative URLs to absolute
            if url and not url.startswith("http"):
                url = urljoin(base_url, url)

        # Column 1: Target
        target = cols[1].get_text(strip=True)

        # Column 2: Date - parse to ISO format
        date_str = cols[2].get_text(strip=True)
        date_iso = parse_date_to_iso(date_str)

        if name:  # Only add if we have at least a name
            update_entry: dict[str, Any] = {
                "id": current_id,
                "name": name,
                "target": target,
                "date": date_iso,
            }
            if url:
                update_entry["url"] = url

            updates.append(update_entry)
            current_id += 1

    return updates


def save_updates_to_json(
    updates: list[dict[str, Any]], language_code: str, output_dir: str = "data/updates"
) -> None:
    """
    Save security updates to a JSON file for a specific language.

    Updates are sorted by ID in ascending order (oldest to newest).

    Args:
        updates: List of security update dictionaries
        language_code: Language code (e.g., 'en-us', 'es-es')
        output_dir: Directory to save the JSON files (relative to project root)
    """
    if output_dir == "data/updates":
        database.save_updates(
            language_code, sorted(updates, key=lambda x: int(x.get("id", 0)))
        )
        return
    # Resolve path relative to project root
    output_path = get_project_root() / output_dir
    output_path.mkdir(parents=True, exist_ok=True)

    # Sort updates by ID in ascending order (oldest to newest)
    # IDs are always integers, but use .get() for defensive programming
    sorted_updates = sorted(updates, key=lambda x: int(x.get("id", 0)))

    output_file = output_path / f"{language_code}.json"
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(sorted_updates, f, indent=2, ensure_ascii=False)


def create_update_trigger(updated_languages: list[str]) -> None:
    """
    Create a trigger file to notify the bot service of new updates.

    Args:
        updated_languages: List of language codes that have new updates
    """
    if not updated_languages:
        return

    trigger_data = {
        "updated_languages": updated_languages,
    }
    database.enqueue_job("updates", trigger_data)


def detect_changes(
    language_urls: dict[str, str], tracking_data: dict[str, dict[str, str]]
) -> list[str]:
    """
    Detect which language URLs have changed or are new.

    Args:
        language_urls: Current language URLs mapping
        tracking_data: Previous tracking data

    Returns:
        List of language codes that need to be processed
    """
    changed_languages: list[str] = []

    for lang_code, url in language_urls.items():
        # Check if this is a new language or URL has changed
        if lang_code not in tracking_data:
            changed_languages.append(lang_code)
        elif tracking_data[lang_code].get("url") != url:
            changed_languages.append(lang_code)

    return changed_languages


@dataclass
class ScanMetrics:
    requests: int = 0
    _lock: Lock = field(default_factory=Lock)

    def count_attempt(self) -> None:
        with self._lock:
            self.requests += 1


@dataclass
class ScrapedPage:
    updates: list[dict[str, Any]]
    etag: str | None
    last_modified: str | None


class ExtractionError(ValueError):
    """Apple responded, but the expected security-update table could not be read."""


def _download_updates(
    url: str,
    session: requests.Session,
    validators: dict[str, str],
    metrics: ScanMetrics,
) -> ScrapedPage | None:
    started = time.monotonic()
    response = fetch_apple_page(
        url, session, validators=validators, count_attempt=metrics.count_attempt
    )
    downloaded_at = time.monotonic()
    if response.status_code == 304 and validators:
        logger.debug(
            "Apple page unchanged: %s download=%.2fs", url, downloaded_at - started
        )
        return None
    try:
        updates = extract_security_updates_table(response.text, response.url)
    except Exception as error:
        raise ExtractionError(str(error)) from error
    logger.debug(
        "Scraped %s: download=%.2fs parse=%.2fs rows=%d",
        url,
        downloaded_at - started,
        time.monotonic() - downloaded_at,
        len(updates),
    )
    if not updates:
        raise ExtractionError("No security updates found in the page")
    return ScrapedPage(
        updates,
        response.headers.get("ETag") if not response.history else None,
        response.headers.get("Last-Modified") if not response.history else None,
    )


def report_scraping_failure(source: str, error: Exception, **context: str) -> None:
    """Keep failures visible even if writing the administrative alert also fails."""
    logger.warning("%s failed (%s): %s", source, context, error)
    try:
        create_error_trigger(get_project_root(), source, str(error), context)
    except Exception:
        logger.exception("Could not save scraping alert")


def scan_languages(
    language_urls: dict[str, str], *, force: bool = False, notify: bool = True
) -> int:
    """Fetch and parse with bounded concurrency, persisting each result in turn."""
    if not language_urls:
        return 0
    failed = updated = cached = 0
    started = time.monotonic()
    metrics = ScanMetrics()
    saved_validators = {} if force else database.load_scrape_validators()
    languages = iter(language_urls.items())
    workers = min(MAX_DOWNLOADS, len(language_urls))
    try:
        spread = int(os.environ.get("CRAZYONES_SCAN_SPREAD_SECONDS", "0"))
        if not 0 <= spread <= MAX_SCAN_SPREAD_SECONDS:
            raise ValueError
    except ValueError:
        logger.warning("CRAZYONES_SCAN_SPREAD_SECONDS must be an integer from 0 to 600")
        spread = 0
    spacing = (
        min(5.0, spread / (len(language_urls) - 1))
        if not force and len(language_urls) > 1
        else 0
    )
    start_lock = Lock()
    next_start = 0.0

    def download(
        url: str, session: requests.Session, validators: dict[str, str]
    ) -> ScrapedPage | None:
        nonlocal next_start
        if spacing:
            with start_lock:
                delay = next_start - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                next_start = time.monotonic() + spacing
        return _download_updates(url, session, validators, metrics)

    with ExitStack() as stack:
        sessions = [stack.enter_context(requests.Session()) for _ in range(workers)]
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))

        def queue(code: str, url: str, session: requests.Session) -> None:
            saved_url, validators = saved_validators.get(code, ("", {}))
            future = pool.submit(
                download,
                url,
                session,
                validators if url == saved_url else {},
            )
            pending[future] = (code, url, session)

        pending: dict[Future[ScrapedPage | None], tuple[str, str, requests.Session]]
        pending = {}
        for session, (code, url) in zip(sessions, languages, strict=False):
            queue(code, url, session)
        while pending:
            future = next(as_completed(pending))
            code, url, session = pending.pop(future)
            next_language = next(languages, None)
            if next_language is not None:
                next_code, next_url = next_language
                queue(next_code, next_url, session)
            try:
                page = future.result()
                if page is None:
                    database.save_scrape_result(code, url, "not_modified")
                    cached += 1
                    continue
                if database.save_scraped_updates(
                    code,
                    url,
                    compute_updates_hash(page.updates),
                    page.updates,
                    etag=page.etag,
                    last_modified=page.last_modified,
                    force=force,
                    notify=notify,
                ):
                    updated += 1
            except Exception as error:
                failed += 1
                if isinstance(error, ExtractionError):
                    outcome = "extraction"
                elif (
                    isinstance(error, requests.HTTPError) and error.response is not None
                ):
                    outcome = f"HTTP {error.response.status_code}"
                elif isinstance(error, requests.RequestException):
                    outcome = "network"
                else:
                    outcome = "storage"
                try:
                    database.save_scrape_result(code, url, outcome)
                except Exception:
                    logger.exception(
                        "Could not save regional scraping status for %s", code
                    )
                report_scraping_failure(
                    "monitor_apple_updates", error, language_code=code, url=url
                )

    logger.info(
        "Apple scan finished in %.2fs: checked=%d requests=%d cached=%d "
        "changed=%d failed=%d peak_rss_mib=%s",
        time.monotonic() - started,
        len(language_urls),
        metrics.requests,
        cached,
        updated,
        failed,
        peak_rss_mib(),
    )
    return failed


def main() -> None:
    """Scan the saved language catalog."""
    database.initialize_database()
    scan_languages(load_language_urls())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
