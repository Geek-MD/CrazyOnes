"""Measure each CrazyOnes process and the Linux host visible through procfs."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Any

try:
    from . import database
    from .utils import peak_rss_mib
except ImportError:
    import database  # type: ignore[import-not-found,no-redef]
    from utils import peak_rss_mib  # type: ignore[import-not-found,no-redef]

logger = logging.getLogger(__name__)

SAMPLE_SECONDS = 60
STALE_SECONDS = 150
HOST_CPU_LIMIT = 85
APP_CPU_LIMIT = 25
AVAILABLE_MEMORY_LIMIT = 15
CONSECUTIVE_SAMPLES = 3
ALERT_COOLDOWN_SECONDS = 1800


@dataclass(frozen=True)
class CpuTicks:
    total: int
    idle: int
    cores: int


def _proc_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="ascii", errors="replace")
    except OSError:
        return ""


def _host_cpu_ticks() -> CpuTicks | None:
    rows = [line.split() for line in _proc_text("/proc/stat").splitlines()]
    if not rows or not rows[0] or rows[0][0] != "cpu" or len(rows[0]) < 6:
        return None
    # guest and guest_nice are already included in user and nice.
    values = [int(value) for value in rows[0][1:9]]
    cores = sum(
        1 for row in rows if row and row[0][3:].isdigit() and row[0].startswith("cpu")
    )
    return CpuTicks(sum(values), values[3] + values[4], cores) if cores else None


def _memory_field(data: str, field: str) -> int | None:
    for line in data.splitlines():
        key, _, value = line.partition(":")
        if key == field:
            return int(value.split()[0])
    return None


def _host_available_memory() -> float | None:
    data = _proc_text("/proc/meminfo")
    total = _memory_field(data, "MemTotal")
    available = _memory_field(data, "MemAvailable")
    return 100 * available / total if total and available is not None else None


def _process_memory() -> tuple[float | None, float | None]:
    data = _proc_text("/proc/self/status")
    rss = _memory_field(data, "VmRSS")
    peak = _memory_field(data, "VmHWM")
    if peak is None:
        platform_peak = peak_rss_mib()
        peak_mib = float(platform_peak) if platform_peak != "unavailable" else None
    else:
        peak_mib = peak / 1024
    return rss / 1024 if rss is not None else None, peak_mib


@dataclass
class Phase:
    started: float
    cpu_started: float
    peak_mib: float | None = None

    def measure(
        self, now: float, cpu: float, rss: float | None
    ) -> dict[str, float | None]:
        seconds = max(0.0, now - self.started)
        if rss is not None:
            self.peak_mib = rss if self.peak_mib is None else max(self.peak_mib, rss)
        return {
            "seconds": seconds,
            "cpu_pct": 100 * (cpu - self.cpu_started) / seconds if seconds else None,
            "peak_mib": self.peak_mib,
        }


@dataclass(frozen=True)
class Interval:
    sampled_at: float
    process_cpu_pct: float | None
    host_cpu_pct: float | None
    host_cpu_cores: int | None
    host_memory_available_pct: float | None


class ProcessSampler:
    """Sample in a background thread even during synchronous or async work."""

    def __init__(self, service: str) -> None:
        self.service = service
        self._lock = Lock()
        self._wake = Event()
        self._stop = Event()
        self._running = False
        self._activities: Counter[str] = Counter()
        self._previous: dict[str, dict[str, float | None]] = {}
        self._phase = Phase(0, 0)

    @property
    def _phase_name(self) -> str:
        return "+".join(sorted(self._activities)) or "idle"

    @contextmanager
    def running(self) -> Iterator[None]:
        with self._lock:
            self._activities.clear()
            self._previous.clear()
            self._phase = Phase(time.monotonic(), time.process_time())
            self._running = True
            self._stop.clear()
            self._wake.clear()
        worker = Thread(target=self._run, name=f"{self.service}-resources", daemon=True)
        worker.start()
        try:
            yield
        finally:
            with self._lock:
                self._running = False
                self._stop.set()
            self._wake.set()
            worker.join()

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        active = self._change_phase(name, entering=True)
        try:
            yield
        finally:
            if active:
                self._change_phase(name, entering=False)

    def _change_phase(self, name: str, *, entering: bool) -> bool:
        with self._lock:
            if not self._running:
                return False
            previous_name = self._phase_name
            if entering:
                self._activities[name] += 1
            else:
                self._activities[name] -= 1
                if not self._activities[name]:
                    del self._activities[name]
            if previous_name != self._phase_name:
                now, cpu = time.monotonic(), time.process_time()
                rss, _ = _process_memory()
                self._previous[previous_name] = self._phase.measure(now, cpu, rss)
                self._phase = Phase(now, cpu, rss)
                self._wake.set()
            return True

    def _run(self) -> None:
        next_sample = 0.0
        previous: tuple[float, float, CpuTicks | None] | None = None
        interval: Interval | None = None
        while True:
            self._wake.clear()
            try:
                with self._lock:
                    stopping = self._stop.is_set()
                    now, cpu = time.monotonic(), time.process_time()
                    sampled_at = time.time()
                    rss, peak = _process_memory()
                    if now >= next_sample:
                        ticks = _host_cpu_ticks()
                        process_pct = host_pct = None
                        if previous is not None:
                            previous_time, previous_cpu, previous_ticks = previous
                            process_pct = (
                                100 * (cpu - previous_cpu) / (now - previous_time)
                            )
                            if (
                                ticks
                                and previous_ticks
                                and ticks.cores == previous_ticks.cores
                            ):
                                delta = ticks.total - previous_ticks.total
                                if delta > 0:
                                    idle = ticks.idle - previous_ticks.idle
                                    host_pct = 100 * max(
                                        0.0, min(1.0, 1 - idle / delta)
                                    )
                        previous = now, cpu, ticks
                        next_sample = now + SAMPLE_SECONDS
                        interval = Interval(
                            sampled_at,
                            process_pct,
                            host_pct,
                            ticks.cores if ticks else None,
                            _host_available_memory(),
                        )
                    phase = self._phase_name
                    phases = self._previous | {
                        phase: self._phase.measure(now, cpu, rss)
                    }
                    snapshot = {
                        "sampled_at": sampled_at,
                        "running": self._running,
                        "phase": phase,
                        "phases": phases,
                        "rss_mib": rss,
                        "peak_mib": peak,
                        "interval": asdict(interval) if interval else {},
                    }
                database.save_resource_state(self.service, snapshot)
                logger.info(
                    "service=%s phase=%s cpu_phase_pct=%s rss_mib=%s "
                    "phase_peak_rss_mib=%s process_peak_rss_mib=%s",
                    self.service,
                    phase,
                    phases[phase]["cpu_pct"],
                    rss,
                    phases[phase]["peak_mib"],
                    peak,
                )
            except Exception:
                logger.exception("Resource sampling failed for %s", self.service)
            if stopping:
                break
            self._wake.wait(max(1.0, next_sample - time.monotonic()))


MONITOR = ProcessSampler("monitor")
BOT = ProcessSampler("bot")


def fresh_snapshot(snapshot: dict[str, Any], now: float) -> bool:
    return bool(
        snapshot.get("running")
        and 0 <= now - snapshot.get("sampled_at", 0) <= STALE_SECONDS
    )


def pressure_readings(
    state: dict[str, dict[str, Any]], now: float
) -> dict[str, Any] | None:
    """Use one host sample and align the two process CPU readings to its window."""
    bot = state.get("bot", {})
    if not fresh_snapshot(bot, now):
        return None
    host = bot.get("interval", {})
    sampled_at = host.get("sampled_at", 0)
    if not 0 <= now - sampled_at <= STALE_SECONDS:
        return None
    cores = host.get("host_cpu_cores")
    process_cpu = host.get("process_cpu_pct")
    monitor = state.get("monitor", {})
    other = monitor.get("interval", {})
    if (
        process_cpu is not None
        and fresh_snapshot(monitor, now)
        and abs(sampled_at - other.get("sampled_at", 0)) < SAMPLE_SECONDS
    ):
        process_cpu += other.get("process_cpu_pct") or 0
    return {
        "sampled_at": sampled_at,
        "host_cpu": host.get("host_cpu_pct"),
        "app_cpu": process_cpu / cores if cores and process_cpu is not None else None,
        "memory_available": host.get("host_memory_available_pct"),
    }


def evaluate_pressure(
    readings: dict[str, Any], previous: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Count distinct samples and schedule one notification per pressure episode."""
    sampled_at = readings["sampled_at"]
    last_sample = previous.get("sampled_at", 0)
    state: dict[str, Any] = {"sampled_at": sampled_at}
    pending = []
    host_cpu, app_cpu = readings.get("host_cpu"), readings.get("app_cpu")
    memory = readings.get("memory_available")
    limits = {
        "cpu": host_cpu is not None
        and app_cpu is not None
        and host_cpu >= HOST_CPU_LIMIT
        and app_cpu >= APP_CPU_LIMIT,
        "memory": memory is not None and memory <= AVAILABLE_MEMORY_LIMIT,
    }
    for kind, exceeded in limits.items():
        prior = previous.get(kind, {})
        count = prior.get("count", 0)
        sent = prior.get("sent", False)
        last_sent = prior.get("last_sent", 0)
        if not exceeded:
            count, sent = 0, False
        elif sampled_at != last_sample:
            gap = sampled_at - last_sample
            count = count + 1 if 0 < gap <= 1.5 * SAMPLE_SECONDS else 1
        if (
            count >= CONSECUTIVE_SAMPLES
            and not sent
            and (not last_sent or sampled_at - last_sent >= ALERT_COOLDOWN_SECONDS)
        ):
            pending.append(kind)
        state[kind] = {"count": count, "sent": sent, "last_sent": last_sent}
    return state, pending
