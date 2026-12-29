import asyncio
from machine import Pin, UART

from bt.commands import CMD_FAN, CMD_HIGH_HEAT, CMD_LOW_HEAT, CMD_OSC, HeaterState

UART_ID = 2
UART_BAUD = 9600
UART_RX_PIN = 16
UART_TX_PIN = 17
SSR_PIN = 5

# Fan speed presets (0=Off, 1=Low, 2=Mid, 3=High)
FAN_RPMS = (0, 1200, 1450, 1700)

PWM_PERIOD_MS = 2000
PWM_STEP_MS = 20

COOLDOWN_LOW_S = 15
COOLDOWN_MED_S = 25
COOLDOWN_HIGH_S = 40


class HeaterBus:
    """Manages UART2 MITM bridge and active-high Crydom SSR on D5."""

    def __init__(self, debug: bool = False) -> None:
        self._debug = debug
        self._uart = UART(UART_ID, baudrate=UART_BAUD, rx=Pin(UART_RX_PIN), tx=Pin(UART_TX_PIN), timeout=10)
        self._ssr = Pin(SSR_PIN, Pin.OUT, value=1)  # ON at boot for stock panel passthrough
        self.override = False
        self._frame = self.build_frame(0, 0x00, False)

    @staticmethod
    def build_frame(rpm: int, ptc_mask: int, osc: bool) -> bytes:
        body = bytes([0x55, 0xAA, 0x09, (rpm >> 8) & 0xFF, rpm & 0xFF, ptc_mask & 0x03, int(osc), 0x00])
        return body + bytes([sum(body) & 0xFF])

    def set_ssr(self, on: bool) -> None:
        self._ssr.value(1 if on else 0)

    def send_state(self, speed: int, ptc1: bool, ptc2: bool, osc: bool, ssr_on: bool) -> None:
        self.override = True
        rpm = FAN_RPMS[speed]
        ptc_mask = (0x02 if ptc1 else 0x00) | (0x01 if ptc2 else 0x00)
        self._frame = self.build_frame(rpm, ptc_mask, osc)
        self.set_ssr(ssr_on)
        self._uart.write(self._frame)
        if self._debug:
            print(f"UART TX: {self._frame.hex(' ')} | SSR={'ON' if ssr_on else 'OFF'}")

    def forward_uart(self) -> None:
        if self._uart.any():
            data = self._uart.read()
            if data:
                self._uart.write(self._frame if self.override else data)


class HeaterController:
    """High-level heater controller over UART MITM + direct SSR."""

    def __init__(self, oscillate: bool = False, debug: bool = False) -> None:
        self.bus = HeaterBus(debug=debug)
        self.oscillate = oscillate
        self._fan_speed = 0
        self._ptc1 = False
        self._ptc2 = False
        self._ssr_pct = 0
        self._cooldown_task: asyncio.Task | None = None

    def state_bytes(self) -> bytes:
        return HeaterState(
            osc=self.oscillate,
            fan=self._fan_speed,
            ptc1=self._ptc1,
            ptc2=self._ptc2,
            ssr_pct=self._ssr_pct,
        ).pack()

    def _sync(self, ssr_on: bool) -> None:
        self.bus.send_state(
            speed=self._fan_speed,
            ptc1=self._ptc1,
            ptc2=self._ptc2,
            osc=self.oscillate and self._fan_speed > 0,
            ssr_on=ssr_on,
        )

    def _cancel_cooldown(self) -> None:
        if self._cooldown_task is not None:
            self._cooldown_task.cancel()
            self._cooldown_task = None

    async def _cooldown(self, delay_s: int) -> None:
        try:
            await asyncio.sleep(delay_s)
            self._cooldown_task = None
            self.set_fan(0)
        except asyncio.CancelledError:
            pass

    def set_osc(self, on: bool) -> None:
        self.oscillate = on
        self._sync(ssr_on=(self._ptc1 and self._ssr_pct == 100))

    def _default_cooldown(self) -> int:
        if self._ptc2:
            return COOLDOWN_HIGH_S if self._ptc1 else COOLDOWN_MED_S
        return COOLDOWN_LOW_S if self._ptc1 else 0

    def set_fan(self, speed: int) -> None:
        if not (0 <= speed < len(FAN_RPMS)):
            print(f"Incorrect value for set_fan: {speed=}")
            return
        self._cancel_cooldown()
        if speed == 0:
            cooldown_s = self._default_cooldown()
            self._ptc1 = False
            self._ptc2 = False
            self._ssr_pct = 0
            if cooldown_s > 0:
                self._fan_speed = 1
                self._cooldown_task = asyncio.create_task(self._cooldown(cooldown_s))
            else:
                self._fan_speed = 0
            self._sync(ssr_on=False)
        else:
            self._fan_speed = speed
            self._sync(ssr_on=(self._ptc1 and self._ssr_pct == 100))

    def set_low_heat(self, percentage: int) -> None:
        """0-100% of 550W PTC1 via SSR PWM; 0 turns off heat + fan with cooldown."""
        pct = max(0, min(100, percentage))
        if pct == 0:
            self.set_fan(0)
            return
        self._cancel_cooldown()
        if self._fan_speed == 0:
            self._fan_speed = 1
        self._ptc2 = False
        self._ssr_pct = pct
        self._ptc1 = True
        self._sync(ssr_on=(pct == 100))

    def set_high_heat(self, dual: bool) -> None:
        """Run PTC2 (800W) alone or PTC1 + PTC2 (1350W) at full power."""
        self._cancel_cooldown()
        if self._fan_speed == 0:
            self._fan_speed = 1
        self._ptc2 = True
        self._ptc1 = dual
        self._ssr_pct = 100 if dual else 0
        self._sync(ssr_on=dual)

    def handle_ble_command(self, data: bytes) -> bytes | None:
        if len(data) < 2:
            print(f"BLE packet too short: {data}")
            return None
        cmd, val = data[0], data[1]
        if cmd == CMD_OSC:
            self.set_osc(bool(val))
        elif cmd == CMD_FAN:
            self.set_fan(val)
        elif cmd == CMD_LOW_HEAT:
            self.set_low_heat(val)
        elif cmd == CMD_HIGH_HEAT:
            self.set_high_heat(bool(val))
        else:
            print(f"Unknown BLE command: {cmd:#04x}")
            return None
        return self.state_bytes()

    @property
    def _pwm_active(self) -> bool:
        return self._ptc1 and 0 < self._ssr_pct < 100 and self._fan_speed > 0

    async def _uart_loop(self) -> None:
        while True:
            self.bus.forward_uart()
            await asyncio.sleep(0.01)

    async def _pwm_loop(self) -> None:
        while True:
            if self._pwm_active:
                on_ms = max(PWM_STEP_MS, ((PWM_PERIOD_MS * self._ssr_pct) // 100 // PWM_STEP_MS) * PWM_STEP_MS)
                self.bus.set_ssr(True)
                await asyncio.sleep(on_ms / 1000)
                if self._pwm_active:
                    self.bus.set_ssr(False)
                    await asyncio.sleep((PWM_PERIOD_MS - on_ms) / 1000)
            else:
                await asyncio.sleep(PWM_STEP_MS / 1000)

    async def run(self) -> None:
        await asyncio.gather(self._uart_loop(), self._pwm_loop())

