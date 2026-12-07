#!/usr/bin/env python3
"""
Script to scrape Apple Updates page and extract language-specific URLs.

This script fetches the Apple Updates page and extracts all language-specific
URLs from the header, saving them to a JSON file. It also generates a mapping
of language codes to their display names based on the URLs found.
"""

import json
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    from . import database
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]

try:
    # Try relative import (when used as a module)
    from .generate_language_names import (  # type: ignore[import-not-found,no-redef]  # noqa: E501,I001
        update_language_names,
    )
    from .utils import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
        create_scraping_error_trigger as create_error_trigger,
        fetch_apple_page,
    )
except ImportError:
    # Fall back to absolute import (when run directly)
    from generate_language_names import (  # type: ignore[import-not-found,no-redef]  # noqa: E501,I001
        update_language_names,
    )
    from utils import (  # type: ignore[import-not-found,no-redef]  # noqa: I001
        create_scraping_error_trigger as create_error_trigger,
        fetch_apple_page,
    )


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


def fetch_apple_updates_page(url: str) -> str:
    """
    Fetch the Apple Updates page with proper User-Agent to avoid blocking.

    Args:
        url: The URL of the Apple Updates page

    Returns:
        The HTML content of the page

    Raises:
        requests.RequestException: If the request fails
    """
    with requests.Session() as session:
        return fetch_apple_page(url, session).text


def extract_language_urls(html_content: str, base_url: str) -> dict[str, str]:
    """
    Extract language-specific URLs from the HTML header.

    Args:
        html_content: The HTML content to parse
        base_url: The base URL to resolve relative URLs

    Returns:
        Dictionary mapping language codes to their URLs
    """
    soup = BeautifulSoup(html_content, "lxml")
    language_urls: dict[str, str] = {}

    # Apple uses <link rel="alternate" hreflang="xx-yy"> tags in the head section
    # These contain all the language-specific URLs
    for link_tag in soup.find_all("link", rel="alternate"):
        if link_tag.get("hreflang") and link_tag.get("href"):
            lang_code = str(link_tag["hreflang"])
            url = str(link_tag["href"])
            # Convert relative URLs to absolute if needed
            if not url.startswith("http"):
                url = urljoin(base_url, url)
            language_urls[lang_code] = url

    return language_urls


def save_language_urls_to_json(
    language_urls: dict[str, str], output_file: str = "data/language_urls.json"
) -> None:
    """
    Save language URLs to a JSON file, merging with existing data.

    This function intelligently merges the new URLs with existing ones:
    - Adds new language URLs that weren't present before
    - Updates URLs for languages that changed
    - Removes language URLs that are no longer present

    Args:
        language_urls: Dictionary mapping language codes to URLs
        output_file: Path to the output JSON file (relative to project root)
    """
    if output_file == "data/language_urls.json":
        database.save_languages(language_urls)
        print(f"Language URLs saved to SQLite ({len(language_urls)} languages)")
        return
    # Resolve path relative to project root
    output_path = get_project_root() / output_file
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Load existing data if file exists
    existing_urls: dict[str, str] = {}
    if output_path.exists():
        try:
            with open(output_path, encoding="utf-8") as f:
                existing_urls = json.load(f)
        except (OSError, json.JSONDecodeError):
            print(
                f"Warning: Could not read existing {output_file}, will create new file"
            )
            existing_urls = {}

    # Detect changes
    added_langs = set(language_urls.keys()) - set(existing_urls.keys())
    removed_langs = set(existing_urls.keys()) - set(language_urls.keys())
    updated_langs = {
        lang
        for lang in language_urls.keys() & existing_urls.keys()
        if language_urls[lang] != existing_urls[lang]
    }

    # Write the new data (sorted alphabetically by language code)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(language_urls, f, indent=2, ensure_ascii=False, sort_keys=True)

    # Report changes
    if not existing_urls:
        print(f"Language URLs saved to {output_file}")
        print(f"First time: Found {len(language_urls)} language versions:")
        for lang, url in sorted(language_urls.items()):
            print(f"  {lang}: {url}")
    else:
        print(f"Language URLs updated in {output_file}")
        print(f"Total languages: {len(language_urls)}")

        if added_langs:
            print(f"\n✓ Added {len(added_langs)} new language(s):")
            for lang in sorted(added_langs):
                print(f"  + {lang}: {language_urls[lang]}")

        if removed_langs:
            print(f"\n✗ Removed {len(removed_langs)} language(s):")
            for lang in sorted(removed_langs):
                print(f"  - {lang}: {existing_urls[lang]}")

        if updated_langs:
            print(f"\n↻ Updated {len(updated_langs)} language URL(s):")
            for lang in sorted(updated_langs):
                print(f"  ↻ {lang}:")
                print(f"    Old: {existing_urls[lang]}")
                print(f"    New: {language_urls[lang]}")

        if not added_langs and not removed_langs and not updated_langs:
            print("\n✓ No changes detected in language URLs")
        else:
            # Calculate unchanged only when logging
            unchanged_count = len(language_urls) - len(added_langs) - len(updated_langs)
            if unchanged_count > 0:
                print(f"\n✓ {unchanged_count} language(s) unchanged")


def main() -> None:
    """Main function to orchestrate the scraping process."""
    apple_updates_url = "https://support.apple.com/en-us/100100"

    print(f"Fetching Apple Updates page: {apple_updates_url}\n")
    html_content = fetch_apple_updates_page(apple_updates_url)

    print("Extracting language-specific URLs...")
    language_urls = extract_language_urls(html_content, apple_updates_url)

    if not language_urls:
        if database.load_languages():
            raise ValueError("Apple discovery page has no alternate language URLs")
        print("Warning: No language URLs found. The page structure might have changed.")
        # Add the current URL as a fallback
        language_urls["en-us"] = apple_updates_url

    print()
    save_language_urls_to_json(language_urls)

    # Generate/update language names dynamically
    print("\nUpdating language names...")
    update_language_names()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        create_error_trigger(
            get_project_root(),
            "scrape_apple_updates",
            str(e),
            {"stage": "scrape_apple_updates_main"},
        )
        raise
