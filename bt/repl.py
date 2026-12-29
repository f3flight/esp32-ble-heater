import io
import os
import time
import bluetooth
import micropython

_NUS_UUID = bluetooth.UUID("6E400001-B5A3-F393-E0A9-E50E24DCCA9E")
_NUS_RX_UUID = bluetooth.UUID("6E400002-B5A3-F393-E0A9-E50E24DCCA9E")
_NUS_TX_UUID = bluetooth.UUID("6E400003-B5A3-F393-E0A9-E50E24DCCA9E")

_SECURE_RX = bluetooth.FLAG_WRITE | bluetooth.FLAG_WRITE_NO_RESPONSE | 0x1000 | 0x2000
_SECURE_TX = bluetooth.FLAG_NOTIFY | 0x0200 | 0x0400

NUS_SERVICE = (
    _NUS_UUID,
    (
        (_NUS_TX_UUID, _SECURE_TX),
        (_NUS_RX_UUID, _SECURE_RX),
    ),
)

class BLEReplStream(io.IOBase):
    def __init__(self, ble: bluetooth.BLE, tx_handle: int, rx_handle: int, on_raw_repl=None) -> None:
        self._ble = ble
        self._tx_handle = tx_handle
        self._rx_handle = rx_handle
        self._on_raw_repl = on_raw_repl
        self._rx_buf = bytearray()
        self._tx_buf = bytearray()
        self._conn_handle: int | None = None
        self._flush_pending = False
        self._rx_notify_pending = False

    def handle_write(self, value_handle: int) -> bool:
        if value_handle != self._rx_handle:
            return False
        data = self._ble.gatts_read(self._rx_handle)
        self._rx_buf.extend(data)
        if self._on_raw_repl is not None and (b"\x01" in data or b"\x03" in data):
            try:
                micropython.schedule(self._trigger_raw_repl, None)
            except RuntimeError:
                pass
        else:
            self._schedule_rx_notify()
        return True

    def _schedule_rx_notify(self) -> None:
        if not self._rx_notify_pending:
            self._rx_notify_pending = True
            try:
                micropython.schedule(self._notify_rx, None)
            except RuntimeError:
                self._rx_notify_pending = False

    def _notify_rx(self, _) -> None:
        self._rx_notify_pending = False
        os.dupterm_notify(None)

    def _trigger_raw_repl(self, _) -> None:
        cb = self._on_raw_repl
        self._on_raw_repl = None
        if cb is not None:
            cb()
        self._notify_rx(None)

    def ready_for_raw(self) -> None:
        self._on_raw_repl = None
        if self._rx_buf:
            self._schedule_rx_notify()

    def on_connect(self, conn_handle: int) -> None:
        self._conn_handle = conn_handle
        if self._tx_buf:
            self._schedule_flush()

    def on_disconnect(self, conn_handle: int) -> None:
        if self._conn_handle == conn_handle:
            self._conn_handle = None

    def readinto(self, buf: bytearray) -> int | None:
        if not self._rx_buf:
            return None
        n = min(len(buf), len(self._rx_buf))
        buf[:n] = self._rx_buf[:n]
        self._rx_buf = self._rx_buf[n:]
        return n

    def write(self, buf: bytes | bytearray) -> int:
        self._tx_buf.extend(buf)
        if self._conn_handle is not None:
            self._schedule_flush()
        return len(buf)

    def _schedule_flush(self) -> None:
        if not self._flush_pending:
            self._flush_pending = True
            try:
                micropython.schedule(self._flush, None)
            except RuntimeError:
                self._flush_pending = False

    def _flush(self, _) -> None:
        self._flush_pending = False
        while self._conn_handle is not None and self._tx_buf:
            chunk = bytes(self._tx_buf[:128])
            try:
                self._ble.gatts_notify(self._conn_handle, self._tx_handle, chunk)
                self._tx_buf = self._tx_buf[128:]
            except OSError:
                time.sleep_ms(10)
