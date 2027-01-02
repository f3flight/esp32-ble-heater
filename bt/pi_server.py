import asyncio
import logging
import struct
import subprocess
import threading
import time
from typing import Any

from bless import (
    BlessGATTCharacteristic,
    BlessServer,
    GATTAttributePermissions,
    GATTCharacteristicProperties,
)

from bt.local import PI_UUID_BASE

log = logging.getLogger(__name__)

SERVICE_UUID   = f"{PI_UUID_BASE}0000"
CTRL_CHAR_UUID = f"{PI_UUID_BASE}0001"
STAT_CHAR_UUID = f"{PI_UUID_BASE}0002"
TIME_CHAR_UUID = f"{PI_UUID_BASE}0003"

MODE_MAP = {
    "off": 0,
    "low": 1,
    "med": 2,
    "high": 3,
}

CMD_SHUTDOWN = 0xFF

CLIENT_TIMEOUT = 10.0


class HeaterBLEServer:
    def __init__(self, default_target: float = 21.0):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: BlessServer | None = None
        self._ready = threading.Event()
        self._last_seen: float = 0.0
        self._was_connected: bool = False

        # Control state (read/written by phone & controller)
        self._enabled: bool = False
        self._target_temp: float = default_target
        self._fan_override: int = 0  # 0=Auto, 1..3=Manual speed

        # Status state (updated by controller, read/notified to phone)
        self._indoor_temp: float | None = None
        self._outdoor_temp: float | None = None
        self._humidity: float | None = None
        self._co2: float | None = None
        self._mode: int = 0
        self._value: int = 0
        self._actual_fan: int = 0


    @property
    def is_connected(self) -> bool:
        with self._lock:
            active = self._last_seen > 0.0 and (time.monotonic() - self._last_seen) < CLIENT_TIMEOUT
            if active != self._was_connected:
                log.info(f"BLE client {'connected' if active else 'disconnected'}")
                self._was_connected = active
            return active

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def target_temp(self) -> float:
        with self._lock:
            return self._target_temp

    @property
    def fan_override(self) -> int:
        with self._lock:
            return self._fan_override

    def set_control(self, enabled: bool, target_temp: float, fan_override: int = 0) -> None:
        with self._lock:
            self._enabled = enabled
            self._target_temp = round(target_temp * 2) / 2
            self._fan_override = max(0, min(3, fan_override))

    def update_status(
        self,
        indoor_temp: float | None,
        mode_name: str,
        value: int = 0,
        actual_fan: int = 0,
        outdoor_temp: float | None = None,
        humidity: float | None = None,
        co2: float | None = None,
    ) -> None:
        mode_code = MODE_MAP.get(mode_name, 0)
        with self._lock:
            self._indoor_temp = indoor_temp
            self._outdoor_temp = outdoor_temp
            self._humidity = humidity
            self._co2 = co2
            self._mode = mode_code
            self._value = value if mode_code == 1 else 0
            self._actual_fan = max(0, min(3, actual_fan))
            payload = self._pack_status_unlocked()

        if self._server and self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._notify_status, payload)

    def _pack_control_unlocked(self) -> bytearray:
        target_x2 = max(-128, min(127, round(self._target_temp * 2)))
        return bytearray(struct.pack("<BbB", int(self._enabled), target_x2, self._fan_override))

    @staticmethod
    def _encode_temp_x100(temp: float | None) -> int:
        if temp is None:
            return -32768
        return max(-32767, min(32767, round(temp * 100)))

    def _pack_status_unlocked(self) -> bytearray:
        cargo_x100 = self._encode_temp_x100(self._indoor_temp)
        outdoor_x100 = self._encode_temp_x100(self._outdoor_temp)
        rh = 255 if self._humidity is None else max(0, min(100, round(self._humidity)))
        co2 = 65535 if self._co2 is None else max(0, min(65534, round(self._co2)))
        return bytearray(
            struct.pack("<hhBHBBB", cargo_x100, outdoor_x100, rh, co2, self._mode, self._value, self._actual_fan)
        )

    def _notify_status(self, payload: bytearray) -> None:
        if not self._server:
            return
        try:
            char = self._server.get_characteristic(STAT_CHAR_UUID)
            if char:
                char.value = payload
                self._server.update_value(SERVICE_UUID, STAT_CHAR_UUID)
        except Exception as e:
            log.debug(f"BLE notify skipped: {e}")

    def _touch(self) -> None:
        with self._lock:
            self._last_seen = time.monotonic()

    def _on_read(self, characteristic: BlessGATTCharacteristic, **kwargs: Any) -> bytearray:
        self._touch()
        uuid = str(characteristic.uuid).lower()
        with self._lock:
            if uuid == CTRL_CHAR_UUID:
                return self._pack_control_unlocked()
            if uuid == STAT_CHAR_UUID:
                return self._pack_status_unlocked()
        return bytearray()

    def _on_write(self, characteristic: BlessGATTCharacteristic, value: Any, **kwargs: Any) -> None:
        self._touch()
        uuid = str(characteristic.uuid).lower()
        data = bytes(value)
        characteristic.value = bytearray(data)

        if uuid == CTRL_CHAR_UUID and len(data) == 3:
            enabled_raw, target_x2, fan_raw = struct.unpack("<BbB", data)

            if enabled_raw == CMD_SHUTDOWN:
                with self._lock:
                    self._enabled = False  # Turns heater off during shutdown delay
                log.warning("BLE shutdown command received. Powering off Pi in 1s...")
                threading.Timer(1.0, self._shutdown_system).start()
                return

            with self._lock:
                self._enabled = bool(enabled_raw)
                self._target_temp = target_x2 / 2.0
                self._fan_override = max(0, min(3, fan_raw))
                log.info(
                    f"BLE Control update: enabled={self._enabled}, "
                    f"target={self._target_temp:.1f}°C, fan_override={self._fan_override}"
                )

        elif uuid == TIME_CHAR_UUID and len(data) == 4:
            (epoch_sec,) = struct.unpack("<I", data)
            self._sync_system_time(epoch_sec)

    def _sync_system_time(self, epoch_sec: int) -> None:
        try:
            res = subprocess.run(
                ["sudo", "-n", "date", "-s", f"@{epoch_sec}"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                log.info(f"System clock synced to epoch {epoch_sec}")
            else:
                log.debug(f"Clock sync skipped (no permission): {res.stderr.strip()}")
        except Exception as e:
            log.debug(f"Clock sync error: {e}")

    def _shutdown_system(self) -> None:
        try:
            res = subprocess.run(
                ["sudo", "-n", "poweroff"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode != 0:
                log.error(f"Shutdown failed (no permission): {res.stderr.strip()}")
        except Exception as e:
            log.error(f"Shutdown error: {e}")

    async def _run_async(self) -> None:
        name = f"b{PI_UUID_BASE[:8]}"
        for attempt in range(5):
            try:
                self._server = BlessServer(name=name, loop=self._loop)
                self._server.read_request_func = self._on_read
                self._server.write_request_func = self._on_write

                await self._server.add_new_service(SERVICE_UUID)

                await self._server.add_new_characteristic(
                    SERVICE_UUID,
                    CTRL_CHAR_UUID,
                    GATTCharacteristicProperties.read | GATTCharacteristicProperties.write,
                    self._pack_control_unlocked(),
                    GATTAttributePermissions.read_encryption_required | GATTAttributePermissions.write_encryption_required,
                )
                await self._server.add_new_characteristic(
                    SERVICE_UUID,
                    STAT_CHAR_UUID,
                    GATTCharacteristicProperties.read | GATTCharacteristicProperties.notify,
                    self._pack_status_unlocked(),
                    GATTAttributePermissions.read_encryption_required,
                )
                await self._server.add_new_characteristic(
                    SERVICE_UUID,
                    TIME_CHAR_UUID,
                    GATTCharacteristicProperties.write,
                    bytearray(4),
                    GATTAttributePermissions.write_encryption_required,
                )

                await self._server.start()
                log.info(f"BLE GATT server '{name}' advertising...")
                self._ready.set()
                break
            except Exception as e:
                log.warning(f"BLE start attempt {attempt + 1}/5 failed ({e}), retrying in 1s...")
                await asyncio.sleep(1.0)
        else:
            log.error("BLE GATT server failed to start after 5 attempts")
            return

        while True:
            await asyncio.sleep(1)

    def stop(self) -> None:
        if self._server and self._loop and self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._server.stop(), self._loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass

    def start(self) -> None:
        def _thread_target() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._run_async())

        t = threading.Thread(target=_thread_target, name="ble-gatt-server", daemon=True)
        t.start()
        self._ready.wait(timeout=5.0)
