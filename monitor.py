#!/usr/bin/env python3

import asyncio
import inspect
import logging
import sqlite3
import time
from enum import Enum
from pathlib import Path
from typing import Callable

import aiofiles
from scd4x import SCD4X

log = logging.getLogger(__name__)

Readings = list[tuple[str, float]]

DEVICE_ROOT = Path("/sys/devices/w1_bus_master1")
DEVICE_PREFIX = "28-"
DB_PATH = Path("/var/lib/grafana/sensors.sqlite")

CALIBRATION_DATA = {
    "28-0b2444624a6a": 0.06,   # green
    "28-0b244461ed81": -0.06,  # black
    "28-0b2444513416": -0.06,  # red
}

ALIASES = {
    "28-0b2444624a6a": "Outdoors, C",
    "28-0b244461ed81": "Floor, C",
    "28-0b2444513416": "Cargo, C",
}


class MonitorMode(Enum):
    STOPPED = "stopped"
    LIVE = "live"            # Poll sensors in memory for PWA, no DB writes
    RECORDING = "recording"  # Poll sensors + log session to SQLite


class Sensor:
    def __init__(
        self,
        read_func: Callable,
        *args,
        warmup_seconds: int = 0,
        skip_reads: int = 0,
        **kwargs,
    ) -> None:
        self._read_func = read_func
        self._args = args
        self._kwargs = kwargs
        self._warmup_seconds = warmup_seconds
        self._skip_reads = skip_reads
        self._is_async = inspect.iscoroutinefunction(read_func)
        self._init_time = time.time()
        self._read_counter = 0

    async def read(self) -> Readings:
        if self._skip_reads:
            self._read_counter += 1
            if 1 < self._read_counter <= self._skip_reads + 1:
                return []
            self._read_counter = 1

        try:
            if self._is_async:
                readings = await self._read_func(*self._args, **self._kwargs)
            else:
                readings = await asyncio.to_thread(
                    self._read_func, *self._args, **self._kwargs
                )
        except Exception:
            log.exception(f"Failed to read sensor via {self._read_func.__name__}")
            return []

        if self._warmup_seconds and time.time() - self._init_time < self._warmup_seconds:
            return []

        return [(ALIASES.get(k, k), v) for k, v in readings]


async def _read_temperature(temp_sensor: str) -> Readings:
    async with aiofiles.open(DEVICE_ROOT / temp_sensor / "w1_slave") as f:
        text = await f.read()
    lines = text.splitlines()
    if not lines or not lines[0].endswith("YES"):
        return []
    raw = lines[-1].rsplit(" ", 1)[1][2:]
    value = float(raw) / 1000.0
    return [(temp_sensor, value + CALIBRATION_DATA.get(temp_sensor, 0.0))]


def _read_co2_temp_humidity(device: SCD4X) -> Readings:
    result = device.measure()
    if result is None:
        return []
    co2, temp, humidity, _ = result
    return [
        ("CO2, ppm", co2),
        ("CO2 Sensor, C", temp),
        ("Humidity, %H", humidity),
    ]


class SensorMonitor:
    def __init__(
        self,
        db_path: Path = DB_PATH,
        poll_interval: float = 2.0,
        db_flush_interval: float = 10.0,
    ) -> None:
        self.db_path = db_path
        self.poll_interval = poll_interval
        self.db_flush_interval = db_flush_interval

        self._mode = MonitorMode.STOPPED
        self._sensors: list[Sensor] = []
        self._scd40: SCD4X | None = None
        self._latest: dict[str, tuple[float, float]] = {}
        self._buffer: list[tuple[int, int, str, float]] = []
        self._session_id: int | None = None
        self._last_flush: float = 0.0
        self._task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()

    @property
    def mode(self) -> MonitorMode:
        return self._mode

    def init_hardware(self) -> None:
        if self._sensors:
            return
        if not DEVICE_ROOT.exists():
            raise RuntimeError(f"No W1 master found at {DEVICE_ROOT}")

        for item in sorted(DEVICE_ROOT.glob(f"{DEVICE_PREFIX}*")):
            if item.is_dir():
                self._sensors.append(Sensor(_read_temperature, item.name))

        self._scd40 = SCD4X(quiet=True)
        self._scd40.start_periodic_measurement()
        self._sensors.append(Sensor(_read_co2_temp_humidity, self._scd40))

    def _connect_db(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.db_path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def init_db(self) -> None:
        with self._connect_db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY AUTOINCREMENT)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS measurements (
                    session_id INTEGER NOT NULL,
                    timestamp INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    value REAL NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id)
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS idx_time ON measurements(session_id, timestamp)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_source ON measurements(source)")

    def _start_session(self) -> int:
        with self._connect_db() as db:
            cur = db.execute("INSERT INTO sessions DEFAULT VALUES")
            assert cur.lastrowid is not None
            return cur.lastrowid

    def flush(self) -> None:
        if not self._buffer:
            return
        rows = self._buffer
        self._buffer = []
        self._last_flush = time.time()
        try:
            with self._connect_db() as db:
                db.executemany(
                    "INSERT INTO measurements (session_id, timestamp, source, value) VALUES (?, ?, ?, ?)",
                    rows,
                )
        except Exception:
            log.exception("Failed to flush measurements to SQLite")

    async def poll_once(self) -> dict[str, tuple[float, float]]:
        if not self._sensors:
            self.init_hardware()

        ts = time.time()
        results = await asyncio.gather(*(s.read() for s in self._sensors))

        recording = self._mode == MonitorMode.RECORDING
        session_id = self._session_id
        for readings in results:
            for source, value in readings:
                self._latest[source] = (float(ts), value)
                if recording and session_id is not None:
                    self._buffer.append((session_id, ts, source, value))

        if recording and (ts - self._last_flush >= self.db_flush_interval):
            await asyncio.to_thread(self.flush)

        return dict(self._latest)


    def latest_value(self, source: str) -> tuple[float, float] | None:
        return self._latest.get(source)

    async def set_mode(self, new_mode: MonitorMode) -> None:
        if new_mode == self._mode:
            return

        prev_mode = self._mode
        self._mode = new_mode

        # Leaving RECORDING -> flush buffer and close SQLite session
        if prev_mode == MonitorMode.RECORDING:
            await asyncio.to_thread(self.flush)
            log.info(f"Closed logging session {self._session_id}")
            self._session_id = None

        # Entering RECORDING -> init DB and open a new SQLite session
        if new_mode == MonitorMode.RECORDING:
            self.init_db()
            self._session_id = self._start_session()
            self._last_flush = time.time()
            log.info(f"Started logging session {self._session_id}")

        if new_mode == MonitorMode.STOPPED:
            if self._task and not self._task.done():
                self._wakeup.set()
                await self._task
                self._task = None
            log.info("Sensor monitoring stopped")
        else:
            self.init_hardware()
            await self.poll_once()
            if not self._task or self._task.done():
                self._wakeup.clear()
                self._task = asyncio.create_task(self._run_loop())
            else:
                self._wakeup.set()
            log.info(f"Sensor monitoring mode -> {new_mode.value}")


    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self._mode != MonitorMode.STOPPED:
            self._wakeup.clear()
            t0 = loop.time()
            await self.poll_once()
            elapsed = loop.time() - t0
            wait_for = max(0.0, self.poll_interval - elapsed)
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass
