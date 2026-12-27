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
| 2. Control loop and safety gate | Each hour: plan, verify, turn the plan into commands, pass them through the gate (kill switch, allow list, power caps, a limit on switch-ons, the grid limit), apply them, log every command; a safe default on any failure | **built**, tested on simulated devices (`tests/unit/test_control_loop.py`, `test_control_gate.py`). Prices come from the context it is given; **nothing fetches them automatically yet** (step 6) and **nothing calls `tick` on a timer yet** (step 3) |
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

## Step 2 in detail

`src/wattmagent/control/` holds:

- `schedule.py`: a `Schedule` is, for each hourly slot, the commands to send when the slot begins.
  A power command is restated in every slot (including zero), so a device is never left on an old
  value past the end of the plan. A cycle `start` is sent once, in the slot the plan starts it.
- `sources.py`: `HouseholdPlanSource` plans the local calendar day once, at the first tick of the
  day, with the same inputs and safety pipeline as the web page (heat pump and solar left out).
  `EVPlanSource` holds one charging request given in plain words and, at every tick, replans from
  the car's real charge (plus the charge this hour's order will add), and stops at the target.
- `gate.py`: the safety gate. It only refuses or reduces; a random test checks that it never makes
  a command stronger and never takes the household past its grid limit.
- `controller.py`: `Controller.tick(now)`, meant to run at the start of each hour.

### What the gate checks, in this order

1. Kill switch (stop file or manual trip): only "power off" gets through; starts are refused.
2. Allow list: only listed devices can be commanded.
3. Power caps: more than a device's cap is reduced to the cap.
4. Switch-ons: at most N off-to-on switches per device in 24 hours (default 12). Switching off is
   never blocked.
5. Grid limit: base load plus every device's draw may not pass the household limit. A command that
   would is refused (not shrunk); reductions always pass and free room for others in the same hour.

The device then clamps the command again to what it can physically do.

### What happens when something fails

| Situation | What the loop does |
|---|---|
| Kill switch engaged | Switches off everything that can be switched off; does not even call the planner |
| A planner raises, an earlier plan still covers this hour | Keeps following the earlier plan (`stale_plan`) |
| A planner raises and nothing covers this hour | Switches off everything that can be switched off (`no_plan`) |
| Prices stale or incomplete | The planner returns its own rule-based fallback plan; the loop follows it and says so |
| A tick is missed | Not made up: only the commands of the hour that contains `now` are sent. A cycle whose start hour was missed stays unstarted |
| A car is unplugged | The command is refused by the device and recorded; the loop goes on |

A running programme (washing machine, dishwasher) cannot be paused, so "everything off" leaves it
running and says so in the audit record.

### Limits of this step

- The household day is planned once per day. It does not replan during the day.
- The car and the household are planned separately, as in the API. If both want power in the same
  hour, only the gate's grid limit (and the car's own request) keeps the total in check.
- A refused command is not retried or rerouted; the next hour's plan restates it.
- Time is hourly. Nothing calls `tick` on a schedule yet.
- The audit records are of kind `control` (device ids, kW, rule names, no free text). The page's
  decision log does not show them yet.
