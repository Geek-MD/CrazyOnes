import asyncio
from unittest.mock import AsyncMock, Mock

from scripts import bot_service, database, telegram_bot


def test_only_new_publication_is_delivered_even_below_the_previous_marker(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "runtime.db")
    code = "es-cl"
    url = "https://support.apple.com/es-cl/100100"
    database.save_languages({code: url})
    latest = {"name": "iOS 27.2", "date": "2026-12-12", "target": "iPhone"}
    old = {
        "name": "Safari 27.1",
        "date": "2026-11-10",
        "url": "https://example.test/old",
    }
    added = {"name": "Security Addendum", "date": "2026-12-07", "target": "Mac"}
    edited = old | {"name": "Safari\u00a027.1", "url": "https://example.test/new"}
    baseline = [latest, old]
    database.save_scraped_updates(code, url, "initial", baseline, notify=False)
    database.save_subscription(
        "123",
        {
            "language_code": code,
            "active": True,
            "last_update_block_hash": telegram_bot.register_update_block(
                code, baseline
            ),
            "last_update_signature": telegram_bot.build_update_signature(latest),
        },
    )

    assert database.save_scraped_updates(code, url, "reordered", [edited, latest])
    assert database.claim_jobs("updates") == ([], [])
    assert database.load_updates(code)[0]["url"] == edited["url"]
    assert database.save_scraped_updates(code, url, "inserted", [edited, latest, added])

    another = {"name": "watchOS", "date": "2026-12-08", "target": "Watch"}
    claim = database.claim_update_batch

    def claim_then_publish():
        batch = claim()
        database.save_scraped_updates(
            code, url, "raced", [edited, latest, added, another]
        )
        return batch

    monkeypatch.setattr(database, "claim_update_batch", claim_then_publish)
    monkeypatch.setattr(bot_service, "send_update_notification", AsyncMock())
    application = Mock()
    asyncio.run(bot_service.check_for_new_updates(application))
    sent = bot_service.send_update_notification.await_args.args[3]
    assert [item["name"] for item in sent] == [added["name"]]
    monkeypatch.setattr(database, "claim_update_batch", claim)

    database.enqueue_job(
        "updates",
        {
            "updated_languages": [code],
            "release_identities": [
                database.release_identity(added["name"], added["date"])
            ],
        },
    )
    asyncio.run(bot_service.check_for_new_updates(application))
    assert bot_service.send_update_notification.await_count == 2
    sent = bot_service.send_update_notification.await_args.args[3]
    assert [item["name"] for item in sent] == [another["name"]]

    database.save_scraped_updates(code, url, "withdrawn", [latest])
    database.save_scraped_updates(code, url, "returned", [latest, edited, added])
    assert database.claim_jobs("updates") == ([], [])


def test_retrying_failed_locales_only_uses_those_urls(tmp_path, monkeypatch):
    from scripts import monitor_apple_updates, scrape_apple_updates

    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "runtime.db")
    catalog = {"es-cl": "https://example.test/es", "en-mt": "https://example.test/mt"}
    database.save_languages(catalog)
    database.save_scrape_result("en-mt", catalog["en-mt"], "extraction")
    rows = database.load_scrape_status()
    output = telegram_bot.format_scrape_status("es-cl", rows, None)
    assert "en-mt" in output and "Falló la extracción" in output
    assert "es-cl" not in output
    assert "Sin consulta registrada" in telegram_bot.format_scrape_status(
        "es-cl", rows, "es-cl"
    )

    scan = Mock(return_value=0)
    discover = Mock()
    monkeypatch.setattr(monitor_apple_updates, "scan_languages", scan)
    monkeypatch.setattr(scrape_apple_updates, "main", discover)
    telegram_bot._run_rebuild({"en-mt"})
    discover.assert_not_called()
    scan.assert_called_once_with({"en-mt": catalog["en-mt"]}, force=True)
