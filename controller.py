#!/usr/bin/env -S python

import asyncio
import csv
import logging
import sys
from datetime import datetime
from pathlib import Path
from time import time
from _csv import Writer

from bt.client import HeaterBLE
from bt.pi_server import HeaterBLEServer
from monitor import MonitorMode, SensorMonitor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

LOG_FILE = Path("heater_log.csv")
INDOOR_SENSOR = "Cargo, C"
OUTDOOR_SENSOR = "Outdoors, C"
HUMIDITY_SENSOR = "Humidity, %H"
CO2_SENSOR = "CO2, ppm"

LOOP_INTERVAL = 2.0
DB_FLUSH_INTERVAL = 30
MAX_LAG = 60.0
OSCILLATE = False

# PI controller tuning for 550W SSR modulation (0..100% duty)
KP = 150.0             # % duty per °C of error (down from 250 for smoother steps)
KI = 0.60              # % duty per (°C * second)
KD = 1500.0            # % duty per (°C / second) of cooling rate
TEMP_TAU = 15.0        # seconds: smooths 0.0625°C DS18B20 quantization steps
DERIV_TAU = 15.0       # seconds: additional derivative smoothing

MIN_DUTY = 12          # ~66W floor to limit cold PTC inrush cycling

MED_HEAT_ON = 0.45     # °C below target to engage 900W (PTC2)
MED_HEAT_OFF = 0.20    # °C below target to drop back to 550W PWM
HIGH_HEAT_ON = 0.75    # °C below target to engage 1450W (PTC1 + PTC2)
HIGH_HEAT_OFF = 0.45   # °C below target to drop back to MED

PTC1_WATTS = 550
PTC2_WATTS = 900


class Controller:
    def __init__(self, target_temp: float = 21.0, start_enabled: bool = False):
        self.server = HeaterBLEServer(default_target=target_temp)
        self.server.set_control(start_enabled, target_temp)
        self.server.start()
        self.ble = HeaterBLE()
        self.monitor = SensorMonitor(poll_interval=LOOP_INTERVAL, db_flush_interval=DB_FLUSH_INTERVAL)
        self.integral: float = 0.0
        self.mode: str = "off"
        self.last_timestamp: float | None = None
        self.temp_filt: float | None = None
        self.prev_error: float | None = None
        self.d_error_filt: float = 0.0

        self.off()

    def _latest_readings(self) -> tuple[float | None, float | None, float | None, float | None]:
        indoor = self.monitor.latest_value(INDOOR_SENSOR)
        outdoor = self.monitor.latest_value(OUTDOOR_SENSOR)
        rh = self.monitor.latest_value(HUMIDITY_SENSOR)
        co2 = self.monitor.latest_value(CO2_SENSOR)
        return (
            indoor[1] if indoor else None,
            outdoor[1] if outdoor else None,
            rh[1] if rh else None,
            co2[1] if co2 else None,
        )

    def _push_status(self, mode: str, value: int) -> None:
        if mode == "off" and self.ble.state and self.ble.state.fan > 0:
            self.ble.poll_state()
        indoor, outdoor, rh, co2 = self._latest_readings()
        actual_fan = self.ble.state.fan if self.ble.state else 0
        self.server.update_status(
            indoor,
            mode,
            value,
            actual_fan=actual_fan,
            outdoor_temp=outdoor,
            humidity=rh,
            co2=co2,
        )


    def off(self) -> None:
        """Safe startup/shutdown: force zero heat and oscillation."""
        try:
            self.ble.set_low_heat(0)
            self.ble.set_osc(False)
        except Exception as e:
            log.warning(f"ESP32 heater unreachable while turning off: {e}")
        self.integral = 0.0
        self.temp_filt = None
        self.prev_error = None
        self.d_error_filt = 0.0
        self.mode = "off"
        self._push_status("off", 0)

    def apply_output(self, mode: str, value: int) -> None:
        """Send desired heater commands over BLE."""
        override = self.server.fan_override  # 0=Auto, 1..3=Forced speed
        try:
            if mode == "off":
                if self.ble.is_heating:
                    self.ble.set_low_heat(0)
                    self.ble.set_osc(False)
            elif mode == "low":
                self.ble.set_low_heat(value)
                self.ble.set_fan(override if override else 1)
                self.ble.set_osc(OSCILLATE)
            elif mode in ("med", "high"):
                high = mode == "high"
                self.ble.set_high_heat(high)
                self.ble.set_fan(override if override else (3 if high else 2))
                self.ble.set_osc(OSCILLATE)
        except Exception as e:
            log.warning(f"Failed to send {mode}:{value} to ESP32 heater: {e}")


    def compute_output(self, error: float, dt: float) -> tuple[str, int, int]:
        """Compute (mode, value, assumed_watts) from temperature error (°C)."""
        if self.prev_error is not None and dt > 0:
            raw_d = (error - self.prev_error) / dt
            alpha = dt / (DERIV_TAU + dt)
            self.d_error_filt += alpha * (raw_d - self.d_error_filt)
        self.prev_error = error

        if error <= -0.25:
            self.integral = 0.0
            self.mode = "off"
            return ("off", 0, 0)

        if error >= HIGH_HEAT_ON or (self.mode == "high" and error > HIGH_HEAT_OFF):
            self.mode = "high"
            return ("high", 0, PTC1_WATTS + PTC2_WATTS)

        if error >= MED_HEAT_ON or (self.mode in ("med", "high") and error > MED_HEAT_OFF):
            self.mode = "med"
            return ("med", 0, PTC2_WATTS)

        if self.mode in ("med", "high") and self.integral < 35.0:
            self.integral = 35.0

        effective_ki = KI * 2.5 if error < 0 else KI
        candidate_i = max(0.0, min(100.0, self.integral + effective_ki * error * dt))
        d_term = KD * self.d_error_filt
        output = KP * error + candidate_i + d_term

        if 0.0 < output < 100.0:
            self.integral = candidate_i

        duty = round(max(0.0, min(100.0, output)))
        if 0 < duty < MIN_DUTY:
            # Allow early catch slightly above target if actively cooling
            duty = MIN_DUTY if (error > 0.05 or (error > -0.10 and self.d_error_filt > 0.004)) else 0

        self.mode = "low" if duty > 0 else "off"
        return (self.mode, duty, round(PTC1_WATTS * duty / 100))

    def _desired_monitor_mode(self) -> MonitorMode:
        if self.server.enabled:
            return MonitorMode.RECORDING
        if self.server.is_connected:
            return MonitorMode.LIVE
        return MonitorMode.STOPPED

    async def run(self) -> None:
        write_header = not LOG_FILE.exists() or LOG_FILE.stat().st_size == 0

        try:
            with LOG_FILE.open("a", newline="") as f:
                writer = csv.writer(f)
                if write_header:
                    writer.writerow(["timestamp", "temp", "target", "error", "integral", "mode", "value", "assumed_watts"])

                while True:
                    await self._step(writer, f)
                    await asyncio.sleep(LOOP_INTERVAL)
        except (KeyboardInterrupt, asyncio.CancelledError):
            log.info("Shutting down and exiting")
        finally:
            try:
                self.off()
            except Exception:
                log.exception("Failed to shut down outputs cleanly!")
            self.server.stop()
            await self.monitor.set_mode(MonitorMode.STOPPED)

    async def _step(self, writer: Writer, log_file) -> None:
        desired_mode = self._desired_monitor_mode()
        if self.monitor.mode != desired_mode:
            await self.monitor.set_mode(desired_mode)

        if not self.server.enabled:
            if self.ble.is_heating:
                self.off()
            else:
                self._push_status("off", 0)
            return

        reading = self.monitor.latest_value(INDOOR_SENSOR)
        if reading is None:
            return

        ts, temp = reading
        if ts == self.last_timestamp:
            return

        if time() - ts > MAX_LAG:
            if self.ble.is_heating:
                self.off()
                log.warning("No fresh sensor reading! Shutting down.")
            else:
                self._push_status("off", 0)
            return

        dt = (ts - self.last_timestamp) if self.last_timestamp else LOOP_INTERVAL
        self.last_timestamp = ts

        if self.temp_filt is None:
            self.temp_filt = temp
        else:
            alpha = dt / (TEMP_TAU + dt)
            self.temp_filt += alpha * (temp - self.temp_filt)

        target = self.server.target_temp
        error = target - self.temp_filt
        mode, val, watts = self.compute_output(error, dt)

        self.apply_output(mode, val)
        self._push_status(mode, val)

        writer.writerow([round(ts, 1), round(temp, 2), target, round(error, 3), round(self.integral, 2), mode, val, watts])
        log_file.flush()
        log.info(f"{datetime.fromtimestamp(ts)} | T={temp:.2f}°C (filt={self.temp_filt:.2f}°C, target={target:.1f}°C) | I={self.integral:.1f} -> {mode}:{val} (~{watts}W)")


if __name__ == "__main__":
    target = float(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] else 21.0
    enabled = len(sys.argv) > 1 and bool(sys.argv[1])
    try:
        asyncio.run(Controller(target_temp=target, start_enabled=enabled).run())
    except KeyboardInterrupt:
        pass
