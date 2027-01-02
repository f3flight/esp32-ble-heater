"""Raspberry Pi BLE client for the ESP32 heater controller."""

import asyncio
import atexit
import logging
from threading import Thread
from bleak import BleakClient

from .commands import CMD_OSC, CMD_FAN, CMD_LOW_HEAT, CMD_HIGH_HEAT, HeaterState
from .local import CHAR_UUID, DEVICE_ADDRESS

log = logging.getLogger(__name__)

BLE_TIMEOUT = 8.0


class HeaterBLE:
    """Synchronous BLE command adapter for the ESP32 heater controller."""

    def __init__(self, address: str = DEVICE_ADDRESS):
        self.address = address
        self.client: BleakClient | None = None
        self.loop = asyncio.new_event_loop()
        self._lock = asyncio.Lock()
        self.thread = Thread(target=self._run_loop, daemon=True)
        self.thread.start()
        self.closed = False
        self.state: HeaterState | None = None
        atexit.register(self.close)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def send(self, cmd: int, val: int) -> None:
        if self.closed:
            raise RuntimeError("HeaterBLE is closed")
        future = asyncio.run_coroutine_threadsafe(self._locked_write_and_read(cmd, val), self.loop)
        try:
            self.state = future.result(timeout=BLE_TIMEOUT + 2.0)
        except Exception:
            future.cancel()
            raise
    
    def poll_state(self) -> None:
        if self.closed:
            return
        future = asyncio.run_coroutine_threadsafe(self._locked_read(), self.loop)
        try:
            self.state = future.result(timeout=BLE_TIMEOUT + 2.0)
        except Exception:
            future.cancel()

    async def _locked_read(self) -> HeaterState:
        async with self._lock:
            if self.client is None or not self.client.is_connected:
                self.client = BleakClient(self.address, timeout=BLE_TIMEOUT)
                await self.client.connect()
            raw = await asyncio.wait_for(self.client.read_gatt_char(CHAR_UUID), timeout=BLE_TIMEOUT)
            return HeaterState.unpack(raw)

    async def _locked_write_and_read(self, cmd: int, val: int) -> HeaterState:
        async with self._lock:
            try:
                return await asyncio.wait_for(self._write_and_read(cmd, val), timeout=BLE_TIMEOUT)
            except Exception:
                if self.client is not None:
                    try:
                        await self.client.disconnect()
                    except Exception:
                        pass
                    self.client = None
                raise

    async def _write_and_read(self, cmd: int, val: int) -> HeaterState:
        if self.client is None or not self.client.is_connected:
            self.client = BleakClient(self.address, timeout=BLE_TIMEOUT)
            await self.client.connect()

        for attempt in range(5):
            await self.client.write_gatt_char(CHAR_UUID, bytes([cmd, val]), response=True)
            raw = await self.client.read_gatt_char(CHAR_UUID)
            if len(raw) >= 5:
                return HeaterState.unpack(raw)
            log.debug(f"ESP32 GATT state not ready ({len(raw)} bytes), retrying ({attempt + 1}/5)...")
            await asyncio.sleep(0.25)

        raise RuntimeError(f"ESP32 returned incomplete state ({len(raw)} bytes)")

    @property
    def is_heating(self) -> bool:
        return self.state is not None and (self.state.ptc1 or self.state.ptc2)

    def set_osc(self, on: bool) -> None:
        self.send(CMD_OSC, int(bool(on)))

    def set_fan(self, speed: int) -> None:
        if not 0 <= speed <= 3:
            raise ValueError("fan speed must be 0..3")
        self.send(CMD_FAN, speed)

    def set_low_heat(self, duty: int) -> None:
        if not 0 <= duty <= 100:
            raise ValueError("low heat duty must be 0..100")
        self.send(CMD_LOW_HEAT, duty)

    def set_high_heat(self, dual: bool) -> None:
        self.send(CMD_HIGH_HEAT, int(bool(dual)))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        future = asyncio.run_coroutine_threadsafe(self._disconnect(), self.loop)
        try:
            future.result(timeout=BLE_TIMEOUT)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()

    async def _disconnect(self) -> None:
        if self.client is not None and self.client.is_connected:
            await self.client.disconnect()
