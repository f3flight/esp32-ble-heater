#!/usr/bin/env -S python

import csv
import logging
import sys
from datetime import datetime
from pathlib import Path
from time import sleep, time

from bt.client import HeaterBLE
import monitor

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
HIGH_HEAT_1_ERR = 0.3  # °C below target to use 800W (PTC2)
HIGH_HEAT_2_ERR = 0.6  # °C below target to use 1350W (PTC1 + PTC2)

# Assumed element power ratings (W) for CSV logging
PTC1_WATTS = 550
PTC2_WATTS = 800


class Controller:
    def __init__(self):
        self.ble = HeaterBLE()
        self.integral: float = 0.0
        self.init()

    def init(self) -> None:
        """Safe startup/shutdown: force zero heat and oscillation."""
        self.ble.set_low_heat(0)
        self.ble.set_osc(False)
        self.integral = 0.0

    def apply_output(self, mode: str, value: int) -> None:
        """Send desired heater commands over BLE."""
        if mode == "off":
            self.ble.set_low_heat(0)
            self.ble.set_osc(False)
        elif mode == "low":
            self.ble.set_low_heat(value)
            self.ble.set_osc(OSCILLATE)
            self.ble.set_fan(1)
        elif mode == "high":
            self.ble.set_high_heat(bool(value))
            self.ble.set_osc(OSCILLATE)
            self.ble.set_fan(3 if value else 2)

    def compute_output(self, error: float, dt: float) -> tuple[str, int, int]:
        """Compute (mode, value, assumed_watts) from temperature error (°C)."""
        if error <= -0.2:
            self.integral = 0.0
            return ("off", 0, 0)

        if error >= HIGH_HEAT_2_ERR:
            return ("high", 1, PTC1_WATTS + PTC2_WATTS)
        if error >= HIGH_HEAT_1_ERR:
            return ("high", 0, PTC2_WATTS)

        raw_p = KP * error
        candidate_i = max(0.0, min(100.0, self.integral + KI * error * dt))
        output = raw_p + candidate_i

        if 0.0 < output < 100.0:
            self.integral = candidate_i

        duty = round(max(0.0, min(100.0, output)))
        if 0 < duty < MIN_DUTY:
            duty = MIN_DUTY if error > 0.05 else 0

        return ("low", duty, round(PTC1_WATTS * duty / 100)) if duty > 0 else ("off", 0, 0)


    def run(self, target_temp: float) -> None:
        write_header = not LOG_FILE.exists() or LOG_FILE.stat().st_size == 0
        try:
            with LOG_FILE.open("a", newline="") as f:
                writer = csv.writer(f)
                if write_header:
                    writer.writerow(["timestamp", "temp", "target", "error", "integral", "mode", "value", "assumed_watts"])

                last_timestamp: float | None = None
                while True:
                    latest_timestamp, latest_temp = monitor.latest_value(SENSOR)
                    if latest_timestamp == last_timestamp:
                        pass
                    elif time() - latest_timestamp > MAX_LAG:
                        if self.ble.is_heating:
                            self.apply_output("off", 0)
                            msg = "Shutting down."
                        else:
                            msg = "Staying off."
                        log.warning(f"No fresh sensor reading! {msg}")
                    else:
                        dt = (latest_timestamp - last_timestamp) if last_timestamp else LOOP_INTERVAL
                        last_timestamp = latest_timestamp
                        error = target_temp - latest_temp
                        mode, val, assumed_watts = self.compute_output(error, dt)
                        self.apply_output(mode, val)

                        writer.writerow([
                            round(latest_timestamp, 1),
                            round(latest_temp, 2),
                            target_temp,
                            round(error, 3),
                            round(self.integral, 2),
                            mode,
                            val,
                            assumed_watts,
                        ])
                        f.flush()
                        log.info(
                            f"{datetime.fromtimestamp(latest_timestamp)} | "
                            f"T={latest_temp:.2f}°C (err={error:+.2f}°C) | I={self.integral:.1f} -> {mode}:{val} (~{assumed_watts}W est)"
                        )
                    sleep(LOOP_INTERVAL)
        except (KeyboardInterrupt, SystemExit):
            log.info("Shutting down and exiting")
            self._shutdown()
        except Exception:
            log.error("Exception! Trying to shut down...")
            self._shutdown()
            raise

    def _shutdown(self) -> None:
        try:
            self.init()
        except Exception:
            log.exception("Failed to shut down outputs cleanly!")


if __name__ == "__main__":
    if len(sys.argv) < 2 or not sys.argv[1]:
        sys.exit("Pass temperature as the parameter")
    Controller().run(float(sys.argv[1]))