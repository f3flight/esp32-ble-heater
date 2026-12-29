import time
from bt.server import init_ble, stop_repl

ble = init_ble()

deadline = time.ticks_add(time.ticks_ms(), 5000)
while not stop_repl.is_set() and time.ticks_diff(deadline, time.ticks_ms()) > 0:
    time.sleep_ms(50)

if stop_repl.is_set():
    ble.ready_for_raw()
