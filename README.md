# esp32-ble-heater
Remote-control my heavily modified DREO PTC fan heater from Raspberry Pi over BLE

How to use (a note to myself I guess):
0. Dependencies not (yet) in this repo: monitor.py provides sensor data.
1. VS Codium + MPyFlow extension; install bleak (system-wide or venv up to you)
2. Rename `bt/local.example.py` to `bt/local.py` and change values to real ones.
3. Connect a clean ESP32 over USB
4. Flash MicroPython via MPyFlow extension, and push the project to the board.
5. Open board terminal in MPyFlow.
6. Hard reset the board.
7. Use bluetoothctl on the host / RPi to pair with the ESP32. The passkey will be in the terminal.
8. All done, now you can run code from "controller.py" to control the board.

You don't need a USB connection any longer at this point, rest of programming and debugging can be done over BLE (read below).

Prerequisites for BLE-Serial: install ble-serial (python-ble-serial) :)
Run ./ble-serial.sh
Then you can connect to the board via "mpremote /dev/rfcomm9 resume" for live REPL / debug, or view/update files via MPyFlow (must disable "Soft Reset before Run" option in MPyFlow settings because it interrupts BLE)

Use ./ble-serial.sh -r to trigger rescue mode where all main.py code is skipped.
Steps:
1. keep ESP32 powered off
2. start ./ble-serial.sh -r
3. power on ESP32
4. Profit - it should be waiting for you to connect via "mpremote /dev/rfcomm9 resume" or via MPyFlow, without trying to run any logic in main.py (as long as the protective wrapper in main.py was not altered)

Certain files have to be modified with care as breaking them will break BLE serial access and require connecting over USB to fix.
