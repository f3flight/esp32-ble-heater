import time
from pathlib import Path
import csv

_sim_temp = 17.5
_last_tick = time.time()

def latest_value(sensor: str) -> tuple[float, float]:
    global _sim_temp, _last_tick
    now = time.time()
    dt = now - _last_tick
    _last_tick = now

    # Read latest power from CSV if running, else 0W
    watts = 0
    log_path = Path("heater_log.csv")
    if log_path.exists():
        lines = log_path.read_text().strip().splitlines()
        if len(lines) > 1:
            try:
                watts = int(lines[-1].split(",")[-1])
            except ValueError:
                watts = 0

    # Simple van thermal model: heats up with watts, cools toward 10°C
    heat_gain = (watts / 1350.0) * 0.08 * dt
    heat_loss = (_sim_temp - 10.0) * 0.004 * dt
    _sim_temp += heat_gain - heat_loss
    return (now, round(_sim_temp, 2))
