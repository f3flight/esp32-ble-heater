#!/usr/bin/env -S python

import csv
import logging
import sys
from datetime import datetime
from pathlib import Path
from time import sleep, time

from bt.client import HeaterBLE
from bt.pi_server import HeaterBLEServer
import monitor_sim as monitor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

LOG_FILE = Path("heater_log.csv")
SENSOR = "Cargo, C"
LOOP_INTERVAL = 2
MAX_LAG = 60
OSCILLATE = False

# PI controller tuning for 550W SSR modulation (0..100% duty)
KP = 300.0             # % duty per °C of error
KI = 0.15              # % duty per (°C * second)
MIN_DUTY = 10          # ~55W floor to limit cold PTC inrush cycling
MED_HEAT_ERR = 0.3     # °C below target to use 800W (PTC2)
HIGH_HEAT_ERR = 0.6    # °C below target to use 1350W (PTC1 + PTC2)

PTC1_WATTS = 550
PTC2_WATTS = 900


class Controller:
    def __init__(self, target_temp: float = 21.0, start_enabled: bool = False):
        self.server = HeaterBLEServer(default_target=target_temp)
        self.server.set_control(start_enabled, target_temp)
        self.ble = HeaterBLE()
        self.integral: float = 0.0
        self.last_temp: float = 0.0
        self.last_timestamp: float | None = None
        self.off()

    def off(self) -> None:
        """Safe startup/shutdown: force zero heat and oscillation."""
        self.ble.set_low_heat(0)
        self.ble.set_osc(False)
        self.integral = 0.0
        self.server.update_status(self.last_temp, "off", 0)

    def apply_output(self, mode: str, value: int) -> None:
        """Send desired heater commands over BLE."""
        if mode == "off":
            self.off()
            return
        if mode == "low":
            self.ble.set_low_heat(value)
            self.ble.set_fan(1)
        elif mode in ("med", "high"):
            high = mode == "high"
            self.ble.set_high_heat(high)
            self.ble.set_fan(3 if high else 2)
        self.ble.set_osc(OSCILLATE)

    def compute_output(self, error: float, dt: float) -> tuple[str, int, int]:
        """Compute (mode, value, assumed_watts) from temperature error (°C)."""
        if error <= -0.2:
            self.integral = 0.0
            return ("off", 0, 0)
        if error >= HIGH_HEAT_ERR:
            return ("high", 0, PTC1_WATTS + PTC2_WATTS)
        if error >= MED_HEAT_ERR:
            return ("med", 0, PTC2_WATTS)

        candidate_i = max(0.0, min(100.0, self.integral + KI * error * dt))
        output = KP * error + candidate_i
        if 0.0 < output < 100.0:
            self.integral = candidate_i

        duty = round(max(0.0, min(100.0, output)))
        if 0 < duty < MIN_DUTY:
            duty = MIN_DUTY if error > 0.05 else 0

        return ("low", duty, round(PTC1_WATTS * duty / 100)) if duty > 0 else ("off", 0, 0)

    def run(self) -> None:
        self.server.start()
        write_header = not LOG_FILE.exists() or LOG_FILE.stat().st_size == 0

        try:
            with LOG_FILE.open("a", newline="") as f:
                writer = csv.writer(f)
                if write_header:
                    writer.writerow(["timestamp", "temp", "target", "error", "integral", "mode", "value", "assumed_watts"])

                while True:
                    self._step(writer, f)
                    sleep(LOOP_INTERVAL)
        except (KeyboardInterrupt, SystemExit):
            log.info("Shutting down and exiting")
        finally:
            try:
                self.off()
            except Exception:
                log.exception("Failed to shut down outputs cleanly!")

    def _step(self, writer: csv.writer, log_file) -> None:
        ts, temp = monitor.latest_value(SENSOR)
        self.last_temp = temp

        if not self.server.enabled:
            if self.ble.is_heating:
                self.off()
            else:
                self.server.update_status(temp, "off", 0)
            return

        if ts == self.last_timestamp:
            return

        if time() - ts > MAX_LAG:
            if self.ble.is_heating:
                self.off()
                log.warning("No fresh sensor reading! Shutting down.")
            else:
                self.server.update_status(temp, "off", 0)
            return

        dt = (ts - self.last_timestamp) if self.last_timestamp else LOOP_INTERVAL
        self.last_timestamp = ts

        target = self.server.target_temp
        error = target - temp
        mode, val, watts = self.compute_output(error, dt)

        self.apply_output(mode, val)
        self.server.update_status(temp, mode, val)

        writer.writerow([round(ts, 1), round(temp, 2), target, round(error, 3), round(self.integral, 2), mode, val, watts])
        log_file.flush()
        log.info(f"{datetime.fromtimestamp(ts)} | T={temp:.2f}°C (target={target:.1f}°C) | I={self.integral:.1f} -> {mode}:{val} (~{watts}W)")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1]:
        Controller(target_temp=float(sys.argv[1]), start_enabled=True).run()
    else:
        Controller().run()
