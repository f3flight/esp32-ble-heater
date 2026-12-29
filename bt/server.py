import asyncio
import bluetooth
import os
import random
import struct

from .local import SERVICE_UUID, CHAR_UUID
from .repl import NUS_SERVICE, BLEReplStream
from .secrets import SecretStore

_SERVICE_UUID = bluetooth.UUID(SERVICE_UUID)
_CHAR_UUID = bluetooth.UUID(CHAR_UUID)

_SECURE_RW = (
    bluetooth.FLAG_WRITE | bluetooth.FLAG_READ

    | 0x0200 | 0x0400  # READ_ENCRYPTED | READ_AUTHENTICATED
    | 0x1000 | 0x2000  # WRITE_ENCRYPTED | WRITE_AUTHENTICATED
)

_SERVICE = (_SERVICE_UUID, ((_CHAR_UUID, _SECURE_RW),))

_IRQ_CENTRAL_CONNECT = 1
_IRQ_CENTRAL_DISCONNECT = 2
_IRQ_GATTS_WRITE = 3
_IRQ_ENCRYPTION_UPDATE = 28
_IRQ_GET_SECRET = 29
_IRQ_SET_SECRET = 30
_IRQ_PASSKEY_ACTION = 31

_IO_CAPABILITY_DISPLAY_ONLY = 0
_ADV_TYPE_FLAGS = 0x01
_ADV_FLAGS = 0x02 | 0x04
_PASSKEY_ACTION_DISPLAY = 3


class BLEPeripheral:
    def __init__(self, on_write, initial_state: bytes | None = None, on_raw_repl=None, debug: bool = False) -> None:
        self._debug = debug
        self._ble = bluetooth.BLE()
        self._ble.active(True)
        self._secrets = SecretStore()
        self._on_write = on_write
        self._connections: set[int] = set()

        self._ble.config(bond=True, mitm=True, le_secure=True, io=_IO_CAPABILITY_DISPLAY_ONLY)
        self._ble.irq(self._irq)

        handles = self._ble.gatts_register_services((_SERVICE, NUS_SERVICE))
        ((self._char_handle,),) = handles[:1]

        tx_handle, rx_handle = handles[1]
        self._repl: BLEReplStream | None = BLEReplStream(self._ble, tx_handle, rx_handle, on_raw_repl=on_raw_repl)
        os.dupterm(self._repl)

        if initial_state is not None:
            self.set_state(initial_state)
        self._advertise()

    def set_on_write(self, on_write) -> None:
        self._on_write = on_write

    def ready_for_raw(self) -> None:
        if self._repl:
            self._repl.ready_for_raw()

    def set_state(self, data: bytes) -> None:
        self._ble.gatts_write(self._char_handle, data)

    def _irq(self, event: int, data: tuple) -> bool | bytes | None:
        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle, _, addr = data
            self._connections.add(conn_handle)
            if self._repl:
                self._repl.on_connect(conn_handle)
            if self._debug:
                print(f"Central connected: conn_handle={conn_handle} addr={bytes(addr).hex()}")
        elif event == _IRQ_CENTRAL_DISCONNECT:
            conn_handle, _, addr = data
            self._connections.discard(conn_handle)
            if self._repl:
                self._repl.on_disconnect(conn_handle)
            if self._debug:
                print(f"Central disconnected: conn_handle={conn_handle} addr={bytes(addr).hex()}")
            self._advertise()
        elif event == _IRQ_GATTS_WRITE:
            _, value_handle = data
            if self._repl and self._repl.handle_write(value_handle):
                return
            if value_handle == self._char_handle:
                state = self._on_write(self._ble.gatts_read(self._char_handle))
                if state is not None:
                    self.set_state(state)
        elif event == _IRQ_ENCRYPTION_UPDATE:
            if self._debug:
                _, encrypted, authenticated, bonded, _ = data
                print(f"Encryption update: encrypted={encrypted} authenticated={authenticated} bonded={bonded}")
        elif event == _IRQ_PASSKEY_ACTION:
            conn_handle, action, _ = data
            if action == _PASSKEY_ACTION_DISPLAY:
                passkey = random.randint(0, 999999)
                print(f"BLE pairing passkey: {passkey:06d}")
                self._ble.gap_passkey(conn_handle, action, passkey)
        elif event == _IRQ_GET_SECRET:
            sec_type, index, key = data
            return self._secrets.get_secret(sec_type, index, bytes(key) if key is not None else None)
        elif event == _IRQ_SET_SECRET:
            sec_type, key, value = data
            return self._secrets.set_secret(sec_type, bytes(key), bytes(value) if value is not None else None)

    def _advertise(self, interval_us=500000) -> None:
        adv_data = struct.pack("BB", 2, _ADV_TYPE_FLAGS) + bytes([_ADV_FLAGS])
        self._ble.gap_advertise(interval_us, adv_data)


# global singletons for reliable BLE REPL handling
_ble_instance: BLEPeripheral | None = None
stop_repl = asyncio.Event()


def init_ble(debug: bool = False) -> BLEPeripheral:
    global _ble_instance
    if _ble_instance is None:
        _ble_instance = BLEPeripheral(on_write=lambda _: None, on_raw_repl=stop_repl.set, debug=debug)
    return _ble_instance
