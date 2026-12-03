# From advice to control

WattMagent started as an advice tool. The goal now is a system a household or a workplace can
run all day: it knows the devices and their specifications, takes prices from the internet and a
weather forecast, reads what the user asks for, and **switches the devices itself**, while a web
page shows what is happening and what it saved. This page is the plan and the rules. It is
written before the control exists, so each step below says what is built and what is not.

## The one rule that stays

The language model (if used at all) reads the request and explains the result. It never switches
a device. The optimiser decides, the independent verifier checks every plan, and a **safety gate**
sits between every plan and every device. An always-on controller is exactly where a misread
sentence turns into a car charged at the wrong time, so the model is kept away from the switch.

## Steps

| Step | What it adds | State |
|---|---|---|
| 1. Simulated devices (this page) | EV, battery, hot-water tank and cycle appliances behind one device interface, using the same physics as the planner. Commands are clamped to what the hardware can do and the device says what it applied | **built**, tested (`tests/unit/test_fleet.py`) |
| 2. Control loop and safety gate | Each hour: fetch prices and weather, plan, verify, turn the plan into commands, pass them through the gate (kill switch, per-device limits, a limit on switching too often, safe default on any failure), log every command | not built |
| 3. Simulated household runner | A fake day or week with fake user requests, measuring energy and cost against "run everything immediately". This is where a savings figure comes from | not built |
| 4. Accounts and login | Several users, each with their own household and devices, sessions instead of one shared key, data kept apart per user. Needed before anyone else can use it | not built |
| 5. Live dashboard | Each device now, when the car charges and each appliance runs, energy and money saved today and this week, the command log, a kill-switch button | not built |
| 6. Live prices and weather | Fetched automatically; the weather forecast needs a verified source | not built |
| 7. Fake-user test | Thousands of varied and hostile requests through the whole loop, checking the safety rules every time | not built |
| 8. Real device adapter | Home Assistant switching, off by default and opt-in per device, only after the simulated system has been watched for weeks | not built |

## Honest labels

Everything measured on simulated devices is a **simulated** result, and the page must say so.
Every figure in the catalogue is an assumption. No saving is called a household saving until real
devices and a real meter are connected.

## Step 1 in detail

`src/wattmagent/devices/` holds:

- `control.py`: `Command` (`set_power` with a power in kW, battery positive to charge and negative
  to discharge, or `start` for a cycle appliance), `CommandResult` (accepted or refused, and the
  power really applied), `StepContext` and the `Device` interface a real adapter will implement.
- `simulated.py`: `SimulatedCycle` (a fixed programme that runs once and cannot be paused),
  `SimulatedTank` (full power or off; the thermostat stops the element at the ceiling temperature),
  `SimulatedBattery` (limits, reserve, losses) and `SimulatedEV` (must be plugged in; lossy charger).
- `fleet.py`: `Fleet` applies commands and advances one hour; `fleet_from_household` builds the
  devices a household file lists (cycles by name, `tank`, `battery`, and `ev` when a car is given).

What it does not do yet: the heat pump is not a device (it comes with the control loop), solar and
the fixed loads are not controllable, and nothing decides when to send a command. Time is hourly,
as in the planner.
