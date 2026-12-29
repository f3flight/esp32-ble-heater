import asyncio
import logging
import struct
import subprocess
import threading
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


class HeaterBLEServer:
    def __init__(self, device_name: str = "HeaterPi", default_target: float = 21.0):
        self.device_name = device_name
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: BlessServer | None = None
        self._ready = threading.Event()

        # Control state (read/written by phone & controller)
        self._enabled: bool = False
        self._target_temp: float = default_target

        # Status state (updated by controller, read/notified to phone)
        self._current_temp: float = 0.0
        self._mode: int = 0
        self._value: int = 0

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def target_temp(self) -> float:
        with self._lock:
            return self._target_temp

    def set_control(self, enabled: bool, target_temp: float) -> None:
        with self._lock:
            self._enabled = enabled
            self._target_temp = round(target_temp * 2) / 2  # snap to 0.5°C

    def update_status(self, current_temp: float, mode_name: str, value: int = 0) -> None:
        mode_code = MODE_MAP.get(mode_name, 0)
        with self._lock:
            self._current_temp = current_temp
            self._mode = mode_code
            self._value = value if mode_code == 1 else 0
            payload = self._pack_status_unlocked()

        if self._server and self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._notify_status, payload)

    def _pack_control_unlocked(self) -> bytearray:
        target_x2 = max(-128, min(127, round(self._target_temp * 2)))
        return bytearray(struct.pack("<Bb", int(self._enabled), target_x2))

    def _pack_status_unlocked(self) -> bytearray:
        temp_x100 = max(-32768, min(32767, round(self._current_temp * 100)))
        return bytearray(struct.pack("<hBB", temp_x100, self._mode, self._value))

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

    def _on_read(self, characteristic: BlessGATTCharacteristic, **kwargs: Any) -> bytearray:
        uuid = str(characteristic.uuid).lower()
        with self._lock:
            if uuid == CTRL_CHAR_UUID:
                return self._pack_control_unlocked()
            if uuid == STAT_CHAR_UUID:
                return self._pack_status_unlocked()
        return bytearray()

    def _on_write(self, characteristic: BlessGATTCharacteristic, value: Any, **kwargs: Any) -> None:
        print("Write hit")
        uuid = str(characteristic.uuid).lower()
        data = bytes(value)
        characteristic.value = bytearray(data)
        print(f"{uuid=} {data=}")

        if uuid == CTRL_CHAR_UUID and len(data) == 2:
            enabled_raw, target_x2 = struct.unpack("<Bb", data)
            with self._lock:
                self._enabled = bool(enabled_raw)
                self._target_temp = target_x2 / 2.0
                log.info(f"BLE Control update: enabled={self._enabled}, target={self._target_temp:.1f}°C")

        elif uuid == TIME_CHAR_UUID and len(data) == 4:
            (epoch_sec,) = struct.unpack("<I", data)
            self._sync_system_time(epoch_sec)

    def _sync_system_time(self, epoch_sec: int) -> None:
        try:
            # Non-interactive sudo; succeeds on Pi if NOPASSWD is set for date, safely logs on laptop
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

    async def _run_async(self) -> None:
        self._server = BlessServer(name=self.device_name, loop=self._loop)
        self._server.read_request_func = self._on_read
        self._server.write_request_func = self._on_write

        await self._server.add_new_service(SERVICE_UUID)

        await self._server.add_new_characteristic(
            SERVICE_UUID,
            CTRL_CHAR_UUID,
            GATTCharacteristicProperties.read
            | GATTCharacteristicProperties.write
            | GATTCharacteristicProperties.write_without_response,
            self._pack_control_unlocked(),
            GATTAttributePermissions.readable | GATTAttributePermissions.writeable,
        )
        await self._server.add_new_characteristic(
            SERVICE_UUID,
            STAT_CHAR_UUID,
            GATTCharacteristicProperties.read | GATTCharacteristicProperties.notify,
            self._pack_status_unlocked(),
            GATTAttributePermissions.readable,
        )
        await self._server.add_new_characteristic(
            SERVICE_UUID,
            TIME_CHAR_UUID,
            GATTCharacteristicProperties.write
            | GATTCharacteristicProperties.write_without_response,
            bytearray(4),
            GATTAttributePermissions.writeable,
        )

        await self._server.start()
        log.info(f"BLE GATT server '{self.device_name}' advertising...")
        self._ready.set()

        while True:
            await asyncio.sleep(1)

    def start(self) -> None:
        def _thread_target() -> None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self._run_async())

        t = threading.Thread(target=_thread_target, name="ble-gatt-server", daemon=True)
        t.start()
        self._ready.wait(timeout=5.0)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    srv = HeaterBLEServer()
    srv.start()
    srv.update_status(19.45, "low", 40)
    try:
        while True:
            threading.Event().wait(1)
    except KeyboardInterrupt:
        print("Stopped.")
