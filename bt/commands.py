from collections import namedtuple
import struct

CMD_OSC       = 0x01
CMD_FAN       = 0x02
CMD_LOW_HEAT  = 0x03
CMD_HIGH_HEAT = 0x04

### Protocol:
# cmd Byte  Action                    val Byte
# 0x01      set_osc(bool(val))        0 = off, 1 = on
# 0x02      set_fan(val)              0 = off, 1 = low, 2 = mid, 3 = high
# 0x03      set_low_heat(val)         0..100 (550W PTC1 SSR PWM duty %)
# 0x04      set_high_heat(bool(val))  0 = 800W (PTC2) only, 1 = PTC1 + PTC2 (1350W)


_STATE_FMT = "5B"


class HeaterState(namedtuple("HeaterState", ("osc", "fan", "ptc1", "ptc2", "ssr_pct"))):
    def pack(self) -> bytes:
        return struct.pack(
            _STATE_FMT,
            int(self.osc),
            self.fan,
            int(self.ptc1),
            int(self.ptc2),
            self.ssr_pct,
        )

    @classmethod
    def unpack(cls, data: bytes | bytearray) -> "HeaterState":
        osc, fan, ptc1, ptc2, ssr_pct = struct.unpack(_STATE_FMT, data)
        return cls(bool(osc), fan, bool(ptc1), bool(ptc2), ssr_pct)
