#!/usr/bin/env python3

"""Fake sensor data for testing controller.py logic without all the setup at hand"""

import asyncio
import logging
import math
import time
from enum import Enum
from pathlib import Path

log = logging.getLogger(__name__)


class MonitorMode(Enum):
    STOPPED = "stopped"
    LIVE = "live"
    RECORDING = "recording"


class SensorMonitor:
    def __init__(
        self,
        db_path: Path = Path("sim_sensors.sqlite"),
        poll_interval: float = 2.0,
        db_flush_interval: float = 10.0,
    ) -> None:
        self.db_path = db_path
        self.poll_interval = poll_interval
        self.db_flush_interval = db_flush_interval

        self._mode = MonitorMode.STOPPED
        self._latest: dict[str, tuple[float, float]] = {}
        self._sim_indoor = 17.5
        self._sim_outdoor = 8.4
        self._last_tick = time.time()
        self._task: asyncio.Task | None = None
        self._wakeup = asyncio.Event()

    @property
    def mode(self) -> MonitorMode:
        return self._mode

    def latest_value(self, source: str) -> tuple[float, float] | None:
        return self._latest.get(source)

    async def set_mode(self, new_mode: MonitorMode) -> None:
        if new_mode == self._mode:
            return
        self._mode = new_mode

        if new_mode == MonitorMode.STOPPED:
            if self._task and not self._task.done():
                self._wakeup.set()
                await self._task
                self._task = None
            log.info("[SIM] Sensor monitoring stopped")
        else:
            if not self._task or self._task.done():
                self._last_tick = time.time()
                self._step_physics()
                self._wakeup.clear()
                self._task = asyncio.create_task(self._run_loop())
            else:
                self._wakeup.set()
            log.info(f"[SIM] Sensor monitoring mode -> {new_mode.value}")


    def _step_physics(self) -> None:
        now = time.time()
        dt = now - self._last_tick
        self._last_tick = now

        watts = 0
        log_path = Path("heater_log.csv")
        if log_path.exists():
            lines = log_path.read_text().strip().splitlines()
            if len(lines) > 1:
                try:
                    watts = int(lines[-1].split(",")[-1])
                except ValueError:
                    watts = 0

        # Van thermal model + gentle outdoor/RH drift
        heat_gain = (watts / 1350.0) * 0.08 * dt
        heat_loss = (self._sim_indoor - self._sim_outdoor) * 0.004 * dt
        self._sim_indoor += heat_gain - heat_loss

        outdoor = self._sim_outdoor + 0.3 * math.sin(now / 120.0)
        humidity = max(25.0, min(85.0, 58.0 - (self._sim_indoor - 15.0) * 1.5))

        ts = float(now)
        self._latest["Cargo, C"] = (ts, round(self._sim_indoor, 2))
        self._latest["Outdoors, C"] = (ts, round(outdoor, 2))
        self._latest["Humidity, %H"] = (ts, round(humidity, 1))

    async def _run_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self._mode != MonitorMode.STOPPED:
            self._wakeup.clear()
            t0 = loop.time()
            self._step_physics()
            elapsed = loop.time() - t0
            wait_for = max(0.0, self.poll_interval - elapsed)
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass
