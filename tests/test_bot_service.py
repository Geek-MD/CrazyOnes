#!/usr/bin/env python3
"""
Tests for update-notification marker and trigger logic in bot_service.py.
"""

import asyncio
import json
from unittest.mock import AsyncMock

from scripts import bot_service, database, telegram_bot
from scripts.bot_service import (
    build_update_signature,
    get_last_update_signature,
    get_new_updates_since_signature,
)


def test_build_update_signature_includes_core_fields() -> None:
    """Signature should combine all fields used for update uniqueness."""
    update = {
        "id": 1,
        "name": "iOS 30.1",
        "target": "iPhone",
        "date": "2026-07-03",
        "url": "https://support.apple.com/12345",
    }

    signature = build_update_signature(update)
    assert signature == "iOS 30.1|iPhone|2026-07-03|https://support.apple.com/12345"


def test_get_new_updates_since_signature_returns_new_items_newest_first() -> None:
    """Only updates before marker should be returned, ordered newest->oldest."""
    updates = [
        {"id": 0, "name": "iOS 30.3", "target": "iPhone", "date": "2026-07-04"},
        {"id": 1, "name": "iOS 30.2", "target": "iPhone", "date": "2026-07-03"},
        {"id": 2, "name": "iOS 30.1", "target": "iPhone", "date": "2026-07-01"},
        {"id": 3, "name": "iOS 30.0", "target": "iPhone", "date": "2026-06-29"},
    ]
    marker = build_update_signature(updates[2])

    new_updates, latest_signature, marker_found = get_new_updates_since_signature(
        updates, marker
    )

    assert marker_found is True
    assert latest_signature == build_update_signature(updates[0])
    assert [u["name"] for u in new_updates] == ["iOS 30.3", "iOS 30.2"]


def test_historical_text_edits_do_not_create_old_notifications() -> None:
    """A changed target or non-breaking space must not expose the old backlog."""
    previous_marker = {
        "name": "macOS Sequoia 15.7.7",
        "target": "macOS Sequoia",
        "date": "2026-05-11",
    }
    updates = [
        {"name": "tvOS 27.2.1", "target": "Apple TV", "date": "2026-11-13"},
        {
            "name": "macOS\u00a0Sequoia 15.7.7",
            "target": "macOS Sequoia (updated wording)",
            "date": "2026-05-11",
        },
        {"name": "macOS Sequoia 15.1", "target": "Mac", "date": "2024-10-28"},
    ]

    new_updates, _, marker_found = get_new_updates_since_signature(
        updates, build_update_signature(previous_marker)
    )

    assert marker_found is True
    assert [item["name"] for item in new_updates] == ["tvOS 27.2.1"]


def test_get_new_updates_since_signature_without_marker_sets_baseline() -> None:
    """Missing marker should initialize baseline without sending backlog updates."""
    updates = [
        {"id": 1, "name": "iOS 30.2", "target": "iPhone", "date": "2026-07-03"},
        {"id": 2, "name": "iOS 30.1", "target": "iPhone", "date": "2026-07-01"},
    ]

    new_updates, latest_signature, marker_found = get_new_updates_since_signature(
        updates, None
    )

    assert marker_found is True
    assert new_updates == []
    assert latest_signature == build_update_signature(updates[0])


def test_get_new_updates_since_signature_missing_marker_resets_baseline() -> None:
    """Unknown marker should not notify all history and should reset marker safely."""
    updates = [
        {"id": 1, "name": "iOS 30.2", "target": "iPhone", "date": "2026-07-03"},
        {"id": 2, "name": "iOS 30.1", "target": "iPhone", "date": "2026-07-01"},
    ]

    new_updates, latest_signature, marker_found = get_new_updates_since_signature(
        updates, "nonexistent|marker"
    )

    assert marker_found is False
    assert new_updates == []
    assert latest_signature == build_update_signature(updates[0])


def test_get_last_update_signature_supports_legacy_id() -> None:
    """Legacy last_update_id should be converted to the new signature marker."""
    updates = [
        {"id": 1, "name": "iOS 30.2", "target": "iPhone", "date": "2026-07-03"},
        {"id": 2, "name": "iOS 30.1", "target": "iPhone", "date": "2026-07-01"},
    ]
    subscription = {"active": True, "language_code": "en-us", "last_update_id": 2}

    signature = get_last_update_signature(subscription, updates)

    assert signature == build_update_signature(updates[1])


def test_update_blocks_are_separated_by_language(tmp_path, monkeypatch) -> None:
    """Equal update blocks must be registered independently for each locale."""
    monkeypatch.setattr(
        telegram_bot, "UPDATE_BLOCKS_FILE", str(tmp_path / "update_blocks.json")
    )
    updates = [{"id": 1, "name": "iOS 30.2", "target": "iPhone", "date": "2026-07-03"}]

    block_hash = telegram_bot.register_update_block("en-us", updates)
    telegram_bot.register_update_block("es-cl", updates)

    registry = telegram_bot.load_update_blocks()
    assert block_hash in registry["en-us"]
    assert block_hash in registry["es-cl"]


def test_trigger_is_deleted_only_after_success(tmp_path, monkeypatch) -> None:
    """A completed trigger should be removed after subscriber processing."""
    trigger = tmp_path / "new_updates_trigger.json"
    processing = tmp_path / "new_updates_trigger.processing.json"
    trigger.write_text(json.dumps({"updated_languages": ["en-us"]}))
    monkeypatch.setattr(bot_service, "TRIGGER_FILE", str(trigger))
    monkeypatch.setattr(bot_service, "PROCESSING_TRIGGER_FILE", str(processing))
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_service, "send_new_updates_to_subscribers", send)

    asyncio.run(bot_service.check_for_new_updates(AsyncMock()))

    assert not trigger.exists()
    assert not processing.exists()
    send.assert_awaited_once()


def test_failed_trigger_is_retained_for_retry(tmp_path, monkeypatch) -> None:
    """Failed deliveries should leave claimed work available to the next poll."""
    trigger = tmp_path / "new_updates_trigger.json"
    processing = tmp_path / "new_updates_trigger.processing.json"
    trigger.write_text(json.dumps({"updated_languages": ["en-us"]}))
    monkeypatch.setattr(bot_service, "TRIGGER_FILE", str(trigger))
    monkeypatch.setattr(bot_service, "PROCESSING_TRIGGER_FILE", str(processing))
    send = AsyncMock(return_value=False)
    monkeypatch.setattr(bot_service, "send_new_updates_to_subscribers", send)

    asyncio.run(bot_service.check_for_new_updates(AsyncMock()))

    assert not trigger.exists()
    assert processing.exists()

    send.return_value = True
    asyncio.run(bot_service.check_for_new_updates(AsyncMock()))
    assert not processing.exists()
    assert send.await_count == 2


def test_delivery_does_not_overwrite_a_concurrent_unsubscribe(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "crazyones.db")
    active = {"active": True, "language_code": "en-mt"}
    data = {"name": "Update", "target": "Mac", "date": "2026-12-01"}
    database.save_subscription("1", active)
    database.save_subscription("2", active)
    database.save_subscription("1", active | {"active": False})

    telegram_bot.save_delivery_state("1", active, {}, "en-mt", [data])
    telegram_bot.save_delivery_state("2", active, {}, "en-mt", [data])

    subscriptions = database.load_subscriptions()
    assert subscriptions["1"] == active | {"active": False}
    assert subscriptions["2"][
        "last_notified_update_hash"
    ] == telegram_bot.build_update_hash(data)
