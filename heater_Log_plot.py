#!/usr/bin/env -S python
import sys
from pathlib import Path
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

log_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("heater_log.csv")
COLS = ["timestamp", "temp", "target", "error", "integral", "mode", "value", "assumed_watts"]
first_line = log_path.open().readline().strip()
has_header = first_line.startswith("timestamp")
df = pd.read_csv(log_path, names=None if has_header else COLS)

# Optional: pass a second argument (e.g. "2h" or "30min") to zoom into the end of the log
df["time"] = pd.to_datetime(df["timestamp"], unit="s", utc=True).dt.tz_convert("America/Los_Angeles")
if len(sys.argv) > 2:
    df = df[df["time"] >= df["time"].max() - pd.Timedelta(sys.argv[2])]

fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(12, 8), sharex=True, gridspec_kw={"height_ratios": [2, 1.2, 1]})

# 1. Temperature vs Target
ax1.plot(df["time"], df["temp"], label="Cabin Temp (°C)", color="tab:red", linewidth=1.8)
ax1.plot(df["time"], df["target"], label="Target (°C)", color="black", linestyle="--", linewidth=1.2)
ax1.set_ylabel("Temp (°C)")
ax1.legend(loc="upper left")
ax1.grid(True, alpha=0.3)

# 2. Power Output (Watts) colored by mode
mode_colors = {"off": "lightgray", "low": "tab:blue", "med": "tab:orange", "high": "tab:red"}
ax2.plot(df["time"], df["assumed_watts"], color="tab:blue", alpha=0.4, linewidth=1)
for mode, group in df.groupby("mode"):
    ax2.scatter(group["time"], group["assumed_watts"], label=mode.upper(), color=mode_colors.get(mode, "gray"), s=10)
ax2.set_ylabel("Watts")
ax2.set_ylim(-50, 1550)
ax2.legend(loc="upper left", ncol=4)
ax2.grid(True, alpha=0.3)

# 3. Integral & Low Duty %
ax3.plot(df["time"], df["integral"], label="Integral (%)", color="tab:green", linewidth=1.5)
ax3.plot(df["time"], df["value"], label="Low Duty (%)", color="tab:purple", alpha=0.6, linewidth=1)
ax3.set_ylabel("Duty / Integral (%)")
ax3.set_ylim(-5, 105)
ax3.legend(loc="upper left")
ax3.grid(True, alpha=0.3)

ax3.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
plt.tight_layout()
plt.show()

