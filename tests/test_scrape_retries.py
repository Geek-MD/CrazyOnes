from collections import Counter
from threading import Lock
from unittest.mock import AsyncMock, Mock

import pytest
import requests

from scripts import bot_service, database, monitor_apple_updates, utils

PAGE = """<table class="gb-table"><tr><th>Release</th><th>Target</th><th>Date</th></tr>
<tr><td>Update 2</td><td>Test device</td><td>2026-12-01</td></tr></table>"""


def response(url, status, body="", **headers):
    result = requests.Response()
    result.url = url
    result.status_code = status
    result.headers.update(headers)
    result._content = body.encode()
    result._content_consumed = True
    return result


def test_http_400_and_rate_limit_then_success(monkeypatch):
    url = "https://support.apple.com/fr-fr/100100"
    session = Mock()
    session.get.side_effect = [
        response(url, 400),
        response(url, 429, **{"Retry-After": "6"}),
        response(url, 200, PAGE),
    ]
    sleep = Mock()
    monkeypatch.setattr(utils.time, "sleep", sleep)

    assert utils.fetch_apple_page(url, session).text == PAGE
    assert session.get.call_count == 3
    assert all(call.kwargs["timeout"] == (5, 30) for call in session.get.call_args_list)
    assert [call.args[0] for call in sleep.call_args_list] == [2, 6]


def test_excessive_retry_after_defers_to_next_cycle(monkeypatch):
    session = Mock()
    url = "https://support.apple.com/en-mt/100100"
    session.get.return_value = response(url, 429, **{"Retry-After": "120"})
    sleep = Mock()
    monkeypatch.setattr(utils.time, "sleep", sleep)

    with pytest.raises(requests.HTTPError):
        utils.fetch_apple_page(url, session)

    session.get.assert_called_once()
    sleep.assert_not_called()


def test_scan_isolates_region_failure_and_retries_next_cycle(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "crazyones.db")
    monkeypatch.setattr(utils.time, "sleep", Mock())
    monkeypatch.setattr(monitor_apple_updates, "MAX_DOWNLOADS", 2)
    urls = {
        code: f"https://support.apple.com/{code}/100100"
        for code in ("en-mt", "fr-fr", "es-cl")
    }
    database.save_languages(urls)
    old = {"name": "Update 1", "target": "Test device", "date": "2026-11-01"}
    database.save_scraped_updates("en-mt", urls["en-mt"], "old", [old], notify=False)
    attempts = Counter()
    lock = Lock()
    failing = {urls["en-mt"]}

    def get(self, url, *, headers, timeout):
        with lock:
            attempts[url] += 1
        if url in failing:
            return response(url, 400)
        if headers.get("If-None-Match") == '"v2"':
            return response(url, 304)
        return response(url, 200, PAGE, ETag='"v2"')

    monkeypatch.setattr(requests.Session, "get", get)

    assert monitor_apple_updates.scan_languages(urls) == 1
    assert attempts[urls["en-mt"]] == 2
    assert database.load_updates("en-mt")[0]["name"] == "Update 1"
    assert database.load_tracking()["en-mt"]["hash"] == "old"
    status = {row["code"]: row for row in database.load_scrape_status()}
    assert status["en-mt"]["outcome"] == "HTTP 400"
    assert status["en-mt"]["consecutive_failures"] == 1
    assert status["en-mt"]["last_success_at"] < status["en-mt"]["last_attempt_at"]
    assert (
        database.load_pending_scraping_errors()[0]["context"]["language_code"]
        == "en-mt"
    )
    ids, payloads = database.claim_jobs("updates")
    assert sorted(p["updated_languages"][0] for p in payloads) == ["es-cl", "fr-fr"]
    database.finish_jobs(ids, True)

    failing.clear()
    assert monitor_apple_updates.scan_languages(urls) == 0
    assert database.load_updates("en-mt")[0]["name"] == "Update 2"
    status = {row["code"]: row for row in database.load_scrape_status()}
    assert status["en-mt"]["consecutive_failures"] == 0
    assert status["fr-fr"]["outcome"] == "not_modified"
    (job,) = database.claim_jobs("updates")[1]
    assert job["updated_languages"] == ["en-mt"]
    assert job["release_identities"] == [
        database.release_identity("Update 2", "2026-12-01")
    ]
    assert job["observed_at"]


def test_alert_is_only_acknowledged_after_telegram_confirms(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "crazyones.db")
    monkeypatch.setattr(bot_service, "load_admin_user_id", lambda: "123")
    database.add_scraping_error("monitor", "400", {"locale": "en-mt"})
    application = Mock()
    application.bot.send_message = AsyncMock(
        side_effect=[RuntimeError("offline"), None]
    )

    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(bot_service.check_for_scraping_errors(application))
    assert len(database.load_pending_scraping_errors()) == 1

    asyncio.run(bot_service.check_for_scraping_errors(application))
    assert database.load_pending_scraping_errors() == []


def test_regional_scan_paces_starts_but_manual_refresh_does_not(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "runtime.db")
    urls = {
        code: f"https://example.test/{code}" for code in ("en-mt", "es-cl", "fr-fr")
    }
    database.save_languages(urls)
    monkeypatch.setenv("CRAZYONES_SCAN_SPREAD_SECONDS", "6")
    monkeypatch.setattr(monitor_apple_updates, "MAX_DOWNLOADS", 1)
    clock = 100.0
    starts = []

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    def download(*args):
        starts.append(clock)
        return None

    monkeypatch.setattr(
        monitor_apple_updates,
        "time",
        SimpleNamespace(monotonic=lambda: clock, sleep=sleep),
    )
    monkeypatch.setattr(monitor_apple_updates, "_download_updates", download)
    assert monitor_apple_updates.scan_languages(urls) == 0
    assert starts == [100, 103, 106]
    starts.clear()
    assert monitor_apple_updates.scan_languages(urls, force=True) == 0
    assert starts == [106, 106, 106]
