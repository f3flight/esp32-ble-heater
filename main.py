from bt.server import init_ble, stop_repl

ble = init_ble()

if not stop_repl.is_set():
    import asyncio
    import aiorepl
    from heater import HeaterController

    heater = HeaterController(debug=False)
    ble.set_on_write(heater.handle_ble_command)
    ble.set_state(heater.state_bytes())

    async def main() -> None:
        heater_task = asyncio.create_task(heater.run())
        repl_task = asyncio.create_task(aiorepl.task())
        await stop_repl.wait()
        repl_task.cancel()
        heater_task.cancel()
        try:
            await asyncio.gather(heater_task, repl_task)
        except asyncio.CancelledError:
            pass

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    finally:
        heater.set_low_heat(0)  # just in case turn heater off (both heat and fan).
        ble.ready_for_raw()
