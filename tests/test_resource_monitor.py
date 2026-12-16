import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Chat

from scripts import bot_service, database, resource_monitor, telegram_bot


def test_linux_memory_and_cpu_sources(monkeypatch):
    files = {
        "/proc/stat": "cpu  100 0 20 400 10 0 1 0 8 1\ncpu0 0\ncpu1 0\n",
        "/proc/meminfo": "MemTotal: 10000 kB\nMemAvailable: 1400 kB\n",
        "/proc/self/status": "VmRSS: 51200 kB\nVmHWM: 76800 kB\n",
    }
    monkeypatch.setattr(resource_monitor, "_proc_text", files.__getitem__)
    assert resource_monitor._host_cpu_ticks() == resource_monitor.CpuTicks(531, 410, 2)
    assert resource_monitor._host_available_memory() == 14
    assert resource_monitor._process_memory() == (50, 75)


def test_sampler_keeps_phase_peak_separate_from_process_peak(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "runtime.db")
    database.initialize_database()
    monkeypatch.setattr(resource_monitor, "_process_memory", lambda: (50.0, 75.0))
    sampler = resource_monitor.ProcessSampler("monitor")
    with sampler.running(), sampler.phase("scraping"):
        pass
    state = database.load_resource_state()["monitor"]
    assert state["running"] is False
    assert state["rss_mib"] == 50
    assert state["peak_mib"] == 75
    assert state["phases"]["scraping"]["peak_mib"] == 50
    status = telegram_bot.format_resource_status(
        "es-cl", {"monitor": state}, state["sampled_at"]
    )
    assert "Último RSS: 50.0 MiB" in status
    assert "Pico del proceso desde el arranque: 75.0 MiB" in status
    assert "pico RSS observado 50.0 MiB" in status
    assert "Muestra histórica" in status


def test_pressure_uses_host_share_and_ignores_stale_monitor():
    state = {
        "bot": {
            "running": True,
            "sampled_at": 1000,
            "interval": {
                "sampled_at": 1000,
                "process_cpu_pct": 20,
                "host_cpu_pct": 90,
                "host_cpu_cores": 4,
                "host_memory_available_pct": 12,
            },
        },
        "monitor": {
            "running": True,
            "sampled_at": 990,
            "interval": {"sampled_at": 990, "process_cpu_pct": 80},
        },
    }
    assert resource_monitor.pressure_readings(state, 1005)["app_cpu"] == 25
    state["monitor"]["sampled_at"] = 800
    assert resource_monitor.pressure_readings(state, 1005)["app_cpu"] == 5
    assert resource_monitor.pressure_readings(state, 1200) is None


def test_alert_requires_three_distinct_samples_and_recovers():
    state = {}
    readings = {
        "sampled_at": 1000,
        "host_cpu": 85,
        "app_cpu": 25,
        "memory_available": 15,
    }
    for stamp in (1000, 1000, 1060):
        readings["sampled_at"] = stamp
        state, pending = resource_monitor.evaluate_pressure(readings, state)
        assert pending == []

    readings["sampled_at"] = 1120
    state, pending = resource_monitor.evaluate_pressure(readings, state)
    assert pending == ["cpu", "memory"]
    state["memory"].update(sent=True, last_sent=1120)
    state["cpu"].update(sent=True, last_sent=1120)
    readings["sampled_at"] = 1180
    state, pending = resource_monitor.evaluate_pressure(readings, state)
    assert pending == []

    readings.update(sampled_at=1240, app_cpu=5, memory_available=20)
    state, pending = resource_monitor.evaluate_pressure(readings, state)
    assert pending == []
    assert state["cpu"]["count"] == 0
    assert state["memory"]["sent"] is False
    readings.update(app_cpu=25, memory_available=12)
    for stamp in (1300, 1360, 1420):
        readings["sampled_at"] = stamp
        state, pending = resource_monitor.evaluate_pressure(readings, state)
        assert pending == []  # Recovered and spiked again during the cooldown.


def test_failed_telegram_alert_retries_and_is_sent_only_once(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_FILE", tmp_path / "runtime.db")
    database.initialize_database()
    monkeypatch.setattr(bot_service, "load_admin_user_id", lambda: "123")
    monkeypatch.setattr(bot_service, "get_user_language", lambda chat_id: "es-cl")
    reading = {
        "sampled_at": 1120,
        "host_cpu": 90,
        "app_cpu": 26,
        "memory_available": 12,
    }
    monkeypatch.setattr(
        resource_monitor, "pressure_readings", lambda state, now: reading
    )
    database.save_resource_state(
        "alerts", {"sampled_at": 1060, "cpu": {"count": 2}, "memory": {"count": 2}}
    )
    application = Mock()
    send = AsyncMock(side_effect=[RuntimeError("offline"), None])
    application.bot.send_message = send

    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(bot_service.check_resource_alerts(application))
    assert not database.load_resource_state()["alerts"]["cpu"]["sent"]

    asyncio.run(bot_service.check_resource_alerts(application))
    asyncio.run(bot_service.check_resource_alerts(application))
    assert send.await_count == 2
    assert send.await_args.kwargs["chat_id"] == 123
    assert "Carga alta sostenida" in send.await_args.kwargs["text"]
    assert database.load_resource_state()["alerts"]["cpu"]["sent"]


def test_stat_only_shows_metrics_in_admin_private_chat(monkeypatch):
    message = Mock(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(type=Chat.PRIVATE),
        effective_user=SimpleNamespace(id=123),
        message=message,
    )
    unknown = AsyncMock()
    read = Mock(return_value={})
    monkeypatch.setattr(telegram_bot, "handle_unknown_command", unknown)
    monkeypatch.setattr(telegram_bot, "get_user_language", lambda chat_id: "es-cl")
    monkeypatch.setattr(database, "load_resource_state", read)
    monkeypatch.setattr(telegram_bot, "is_admin", lambda user_id: False)

    context = SimpleNamespace(args=[])
    asyncio.run(telegram_bot.stat_command(update, context))
    unknown.assert_awaited_once()
    read.assert_not_called()

    monkeypatch.setattr(telegram_bot, "is_admin", lambda user_id: True)
    update.effective_chat.type = Chat.GROUP
    asyncio.run(telegram_bot.stat_command(update, context))
    assert "chat privado" in message.reply_text.await_args.args[0]
    read.assert_not_called()

    update.effective_chat.type = Chat.PRIVATE
    asyncio.run(telegram_bot.stat_command(update, context))
    assert "Uso de recursos" in message.reply_text.await_args.args[0]
    read.assert_called_once()
