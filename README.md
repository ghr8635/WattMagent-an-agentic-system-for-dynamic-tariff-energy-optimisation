# WattMagent: an agentic system for dynamic-tariff energy optimisation

WattMagent plans when a household should use electricity, so flexible loads run in cheap
hours, on German day-ahead prices. It plans two things separately: an EV with a home battery,
and a whole household (washing machine, dryer, dishwasher, hot-water tank, air heat pump,
rooftop solar, home battery and listed fixed loads such as fridge and lighting). The household
planner can replan every hour as the sun is observed. It sits on top of existing dynamic tariffs
and home automation instead of replacing them. Everything runs on assumed appliance figures and
simulated or historical data; nothing has controlled a real home.

You tell it what you need in plain language ("80% by 7am, not before 22:00"). It returns a
schedule, checks that schedule independently, and explains it in a few sentences. A small web
page served by the API shows the plan, and the advice can be handed to Home Assistant. It is
**advice only** today: nothing in this repository switches a real device. The goal is a system
that runs a home and switches devices itself; the plan, the safety rules and the first step
(simulated devices) are in `docs/control.md`.

![The web page on synthetic demo prices: price chart with planned hours shaded, plan timeline, planned energy, battery and tank state, decision log](docs/img/ui-light.png)

*The web page, run on **invented** demo prices (the banner says so) with the real planner and the
example battery household. Dark theme and phone width: `docs/img/ui-dark.png`, `docs/img/ui-phone.png`.
Try it yourself in a few minutes: `docs/demo.md`. What this project proves and what it does not:
`docs/portfolio.md`.*

## Design principle

**A deterministic optimiser decides. Language is only the interface. A verifier gates everything.**

```
 "80% by 7am"                                           explanation + plan_id
      |                                                         ^
      v                                                         |
  parse -> validate -> plan (MILP optimiser) -> verify -> explain
  (rules,   (bounds,       |                     |  fail
   or LLM)   rounding)     |                     v
                           |              safe fallback plan
                           v              (charge as early as possible)
                       audit record
```

- **Optimiser:** a mixed-integer linear programme (SciPy / HiGHS) over one planning day, EV
  plus battery. It never calls a model.
- **Language layer:** parsing the request and wording the explanation. By default this is
  deterministic (rules and templates). A language model can replace it, but only as a
  proposal: everything it returns is validated, and numbers it adds are rejected.
- **Verifier and fallback:** every plan is re-checked by separate code (target reached, power
  limits, plug-in hours, battery state, cost against the baseline). If a plan fails, or prices
  are stale or missing, the safe fallback is used. Every decision is written to an audit log.

## Architecture

Four views of the same system. Each box is a module in `src/wattmagent`.

**1. Request path**

```mermaid
flowchart LR
  U[Client or web page] -->|X-API-Key| A[API: key, rate limit, idempotency]
  A --> S[PlanService]
  S --> L[Language layer: rules, optional LLM]
  L --> V[Validate: bounds, rounding]
  V --> O[MILP optimiser]
  O --> W[Independent verifier]
  W -->|pass| E[Explain]
  W -->|fail or stale prices| F[Safe fallback]
  F --> E
  E --> U
  W --> AU[(Audit log)]
  F --> AU
```

**2. Data and planning**

```mermaid
flowchart LR
  SM[SMARD day-ahead prices] --> P[Price provider]
  CSV[Price CSV] --> P
  P --> C[AgentContext: prices, fetch time, time zone]
  H[Household TOML: cycles, tank, battery, fixed loads] --> I[Day inputs]
  C --> I
  I --> M[MILP, HiGHS, 10 s limit]
  M --> PL[Plan]
  PL --> SIM[Simulators: battery, tank, bill]
```

**3. Safety layer**

```mermaid
flowchart TB
  PL[Plan] --> FR{Prices fresh and complete?}
  FR -->|no| FB[Run-immediately fallback]
  FR -->|yes| VR{Verifier: windows, power limits, battery and tank state, cost vs baseline}
  VR -->|fail| FB
  VR -->|pass| OK[Plan accepted]
  FB --> AUD[(Audit record)]
  OK --> AUD
  FB -.->|nothing safe| X[Request refused]
```

**4. Deployment**

```mermaid
flowchart LR
  B[Browser or client] --> CY[Caddy: TLS, /metrics hidden]
  CY --> AP[API container, non-root, read-only]
  AP --> ST[(SQLite state file, one host)]
  AP --> AL[(Audit JSONL)]
  PR[Prometheus, optional profile] -->|scrape /metrics| AP
  PR --> RU[Alert rules, tested in CI]
```

## Web page

The API serves a small page at `/ui`: a request box (calls `POST /v1/plans`), the day-ahead price with the planned hours shaded, a timeline per appliance, tank and battery, planned energy by hour, simulated battery and tank state, and the recent decisions from the audit log. It is plain HTML, CSS and JavaScript with no framework, build step or CDN, and a strict Content-Security-Policy. The API key is typed into the page and held in memory only. It needs a household file (`WATTMAGENT_HOUSEHOLD_FILE`).

**Bars are planned, not measured.** If you set `WATTMAGENT_HA_URL`, `WATTMAGENT_HA_TOKEN` and `WATTMAGENT_HA_ENERGY_ENTITY` (a cumulative kWh sensor), the page overlays measured hourly energy from Home Assistant history as dots. That read is read-only, unverified on a real instance, and the two are not expected to match (the plan uses a fixed base-load profile and assumed appliances). Prices are wholesale only. The heat pump and solar are not part of the page's plan (no verified weather forecast). To try it with invented prices, labelled on the page: `python scripts/demo_prices.py data/demo_prices.csv`, then see `docs/web-ui.md`.

## Home Assistant (advice mode)

Plans can be published to Home Assistant as advice only: a sensor and an event with an expiry on every item. It calls no Home Assistant service and cannot switch a device; dry run is the default. Tested against a fake server, **not yet against a real Home Assistant**. See docs/home-assistant.md.

## Scheduled publishing

`python -m wattmagent.integrations.publisher` plans at the local times you set (for example shortly after the day-ahead prices come out) and publishes the advice to Home Assistant. It is a dry run unless the config says `publish = true`, it publishes advice only (no service call), it has a kill switch (a stop file), runs each slot once, retries briefly, has a daily cap and never replaces a still-valid advice with a fallback. See `docs/home-assistant.md` and `config/publisher.example.toml`. Not run unattended for days or on a real instance yet.

## Status

| Area | State |
|---|---|
| Real price data: SMARD day-ahead (Bundesnetzagentur), converter for exports, **live feed** | done; the live feed was checked against the real service on 2026-11-01. Its layout is read from real responses, not an official contract, so the parser rejects anything unexpected |
| Tariff model (taxes, fees, time-of-use) | done; the shipped example is illustrative only |
| EV and home-battery simulators, baseline planners, backtest harness | done, tested |
| MILP optimiser (EV + battery), whole-household backtest on real prices | done; matches the cheapest-hours bound to the cent on the EV-only case (see `docs/results.md`) |
| Safety layer (verifier, freshness check, fallback, audit log) | done, tested, attacked with deliberately broken plans |
| Agent: request -> validated constraints -> safe plan -> explanation | done; built-in runner and LangGraph runner give identical results (parity test in CI) |
| Deterministic language backend (default), 40 labelled parsing cases | done; graded by `python -m wattmagent.graph --eval` and a CI gate. A regression guard, not a measure of accuracy on real users' wording |
| Replanning from the car's real charge, the time left and fresh prices | done, on request: a client has to call it, nothing triggers it by itself |
| HTTP API: API keys, rate limit, request IDs, idempotency, health and readiness | done, tested; state is in memory by default, or in a SQLite file that survives restarts and is shared by workers on one host (`WATTMAGENT_STATE_FILE`); not for several hosts |
| Observability: Prometheus metrics, JSON logs, suggested alert rules | done; optional Prometheus profile with six alert rules (rule logic checked in CI); **nothing is delivered to anyone yet** (no Alertmanager) |
| CI: lint, types, tests, secret scan, dependency audit, image build, container smoke test, image scan | green on GitHub Actions |
| Docker image (non-root, read-only, no capabilities) | built and smoke-tested in CI; **never run on a real host** |
| Language model backend (Hugging Face / local Ollama) | code and tests done with fakes; **no real model has produced a verified result**. A local 1.5B model answered with garbage, and the free Hugging Face tier has no inference credits |
| Appliances, slice 1: shiftable cycles (washer, dryer, dishwasher) and a hot-water tank, optimiser + independent verifier + safe fallback, TOML households, extensible catalogue | done, tested; all appliance figures are assumptions (`docs/appliances.md`); results are synthetic unless a row says otherwise; reachable through the API for cycles only (see the plain-language row below) |
| Weather feed (Open-Meteo archive: temperature, solar radiation) | done; checked against a real reply and a 1,036-day fetch; forecast endpoint **unverified** |
| Heat pump (building mass as storage, COP from outdoor temperature), optimiser + verifier + fallback | done, tested, **synthetic results only**; the gain depends strongly on the assumed thermal mass (`docs/appliances.md`) |
| Rooftop solar (radiation -> generation, own use, export/curtail, net-bill cost), verified independently | done, tested; on real prices and weather over 1,035 days the optimiser's cost was 23.0% below running immediately (16.9% below a price- and solar-aware rule), model yield about 1,008 kWh/kWp a year (**run made before a one-hour solar-timing fix; rerun pending**, on synthetic data the fix moved the saving by about 1 point); **not household savings** (assumed appliances, export price, synthetic base load, perfect foresight) |
| Home battery (price arbitrage and solar surplus, losses, wear cost, no grid export), optimiser + verifier + fallback | done, tested; **synthetic results only**: the gain is 0.31 EUR/day at an assumed 0.05 EUR/kWh wear cost and is nearly gone at 0.10 and zero at 0.15 (`docs/appliances.md`); planned from API requests on prices alone (no solar there) |
| Plain-language appliance requests through the API ("run the dishwasher before 8pm"): deterministic parser, same safety pipeline, tested | done; a request names cycles, and a hot-water tank and home battery in the household are planned alongside (prices only, no weather). Heat pump and solar are not planned from a request (needs a verified weather forecast); no replanning through the API |
| Fixed loads (fridge, cooking, lighting, TV, standby, home office as hourly profiles), listed per household | done, tested; **illustrative profiles, one shape for every day**, not a forecast (`docs/appliances.md`) |
| Forecast error measured for the sun (persistence, 3-day mean, blind), cost = same days vs perfect foresight | done, tested; **synthetic weather only**: regret 0.3-0.8% without a battery, 1.7-6.5% with one, likely a lower bound (`docs/appliances.md`); no real forecast source, prices/load/temperature still assumed known |
| Hourly replanning with a nowcast of the sun, pinned history, time-consistency tested | done, tested; **synthetic weather only**: wins back about 85% of the persistence-forecast regret (`docs/appliances.md`); not run on real data |
| Simulated devices (EV, battery, hot-water tank, cycle appliances) behind a device interface, commands clamped to the hardware limits | done, tested against the planner's own physics and attacked with broken device code; all figures are catalogue assumptions (`docs/control.md`) |
| Control loop and safety gate: each hour the day plan and a plain-words charging request become commands; the gate (kill switch, allow list, power caps, switch-on limit, grid limit) can only refuse or reduce; a failed plan means a followed earlier plan or everything switched off; every tick is audited | done, tested on **simulated devices only**; mutation-checked (26 deliberate breaks, all caught after four tests were added); **nothing calls it on a timer except the simulated runner, nothing fetches prices for it, and it has never switched a real device**; the household day is planned once a day and not replanned (`docs/control.md`) |
| Simulated household runner: the control loop run hour by hour over fake days and fake users, with the optimiser and with "run at once", on the same devices, prices and gate (`python -m wattmagent.control`) | done, tested, mutation-checked; **SIMULATED**: on 14 days of synthetic prices, seed 1, it saved 49.02 EUR (44.7%) of the run-at-once total with no missed car target and no cold-water hours (`docs/results/control_simulation.txt`). This is a property of the model, not a household saving claim; the baseline is one simple rule and the run leaves out the heat pump and the sun (`docs/control.md`) |
| User accounts: email and password sign-in (scrypt), expiring bearer sessions, lockout after repeated failures, a per-address limit on sign-in, per-user plans and a saved, validated household file; the service API key still works for scripts and Home Assistant | done, tested (76 tests, mutation-checked on the security rules); **not yet used by real people**, no email verification, password reset or two-factor sign-in, and a saved household is not yet used by the planner or the control loop (`docs/accounts.md`) |
| Real forecasts (weather service, load, price publication) | not started; the sun forecast used so far is built from past observations, prices are assumed known, load and temperature are not forecast |
| Web page served by the API (chat, plan timeline, price chart, planned energy by hour, decision log; light and dark) | done; plain HTML/CSS/JS, strict CSP, key held in browser memory only; data routes sit behind the same key and rate limit; checked in headless Chrome here, **not on a real host or with real data**; shows *planned* energy; measured use can be overlaid from Home Assistant history (next row) (`docs/web-ui.md`) |
| Measured consumption on the page: read-only Home Assistant history client, hourly energy from a cumulative meter sensor, dots over the planned bars | done, tested against a local fake server only; **never run against a real Home Assistant** (the history reply layout is written from its documentation); off unless `WATTMAGENT_HA_ENERGY_ENTITY` is set (with `WATTMAGENT_HA_URL` and `WATTMAGENT_HA_TOKEN`); no data is stored, an hour is shown only when the meter had readings at both edges |
| Scheduled advice publisher: plans at set local times and hands the advice (appliance cycles, battery, tank and EV charging) to Home Assistant (config file, state file, kill switch, retries, daily cap, no overwriting valid advice with a worse one) | done; dry run by default, advice only; tested with fakes and a dry-run smoke test against a local API; **not run unattended for days or against a real Home Assistant**; example systemd unit unverified (`docs/home-assistant.md`) |
| Deployment hardening: rollback script tested against a stub `docker` (health check, record, rollback, refusals), Alertmanager in the monitoring profile (default delivers nothing; webhook variant provided), all six alert rules unit-tested, Caddy body limit, lockfile and base-image pin supported by the Dockerfile, publisher as a compose profile | done as far as it can be checked without a host; **`deploy.sh` has not run on a real host, the Alertmanager webhook has not reached a real receiver, the lockfile and digest are not committed yet (run the `Refresh pins` workflow), CI checks for Caddy and Alertmanager have not run yet** (`docs/deploy.md`) |
| Load and failure tests on a real deployment, runbook drills | failure tests done in code; load test written, not run against a deployment |

No household savings figure is claimed. See "Results" below and `docs/results.md`.

## Run it

Python 3.12 or newer.

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m pytest                                      # no network needed
```

**Plan from the command line** (needs a price file, see "Data"):

```bash
python -m wattmagent.graph "80% by 7am, not before 22:00" --csv data/prices_hourly_utc.csv
python -m wattmagent.graph --eval                     # grade the parser on the labelled cases
```

**Run the API on live prices:**

```bash
export WATTMAGENT_API_KEYS="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export WATTMAGENT_PRICE_SOURCE=smard
python -m uvicorn --factory wattmagent.api.app:create_app --port 8000

curl -s localhost:8000/readyz                         # ready only if prices cover the next 24 h
curl -s -X POST localhost:8000/v1/plans \
  -H "X-API-Key: $WATTMAGENT_API_KEYS" -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-0001" -d '{"text": "80% by 7am"}'
# later, with the car's real charge:
curl -s -X POST localhost:8000/v1/plans/<plan_id>/replan \
  -H "X-API-Key: $WATTMAGENT_API_KEYS" -H "Content-Type: application/json" \
  -d '{"current_percent": 55}'
```

Settings are environment variables prefixed `WATTMAGENT_`; `.env.example` lists the main ones.
Details: `docs/api.md`, `docs/replanning.md`, `docs/deploy.md`.

**Appliances (cycles + hot-water tank), described in a TOML file:**

```bash
python -m wattmagent.appliances --household config/households/example.toml --synthetic --days 60
python -m wattmagent.appliances --household config/households/example_heat_pump.toml \
    --csv data/prices_hourly_utc.csv --latitude 52.52 --longitude 13.41   # real weather, fetched
python -m wattmagent.appliances --household config/households/example_battery.toml --synthetic --days 365 --seed 7
python scripts/replanning_value.py --days 120 --seed 7   # what hourly replanning wins back (synthetic)
```

**Backtest on historical prices:**

```bash
python -m wattmagent.data.smard data/raw_smard_prices.csv data/prices_hourly_utc.csv
python -m wattmagent.backtest --csv data/prices_hourly_utc.csv --household \
    --tariff config/tariffs/illustrative_de_household.toml
python -m wattmagent.backtest --synthetic --days 60 --seed 0      # labelled SYNTHETIC
```

## Results

Backtest on **real SMARD day-ahead prices**, 1,004 complete planning days (plug-in 18:00 to the
next 18:00, local time). On spot prices alone, the optimiser's EV charging cost was 32.9% below
charging immediately, and adding the home battery brought it 41.5% below, with the battery wear
cost set to zero. **These are not household savings:** the base load is synthetic, fees and
taxes are ignored in that run, prices for the next 24 hours are assumed known at plug-in, and
the battery's wear cost is an assumption that changes the battery's value a lot (at 8 ct/kWh the
battery's extra gain falls from 0.45 to 0.15 EUR/day). All runs, settings and caveats are in
`docs/results.md`; the raw outputs are in `docs/results/`.

**Whole-household planner, 364 SYNTHETIC days** (synthetic prices and weather, seed 7; cost =
whole net grid bill at spot prices; every plan passed the independent verifier, 0 fallbacks;
raw outputs in `docs/results/`). Assumed appliances, assumed export price, synthetic base load
and perfect foresight of prices: **not household savings, not real-market results.**

| Household | Optimiser vs running everything immediately | File |
|---|---|---|
| Cycles, tank, listed fixed loads, solar (no battery) | -9.0% | `appliances_detailed_synthetic.txt` |
| Same plus heat pump and 10 kWh battery | -27.3% (2.7014 to 1.9640 EUR/day) | `appliances_battery_synthetic.txt` |

The battery's own share depends on the assumed wear cost (0.31 EUR/day at 0.05 EUR/kWh, near zero
from 0.10; `battery_sensitivity_synthetic.txt`). Planning on a sun forecast instead of the true
sun costs 0.3-0.8% without a battery and 1.7-6.5% with one; hourly replanning wins back about
85% of that for a persistence forecast (`forecast_value_*_synthetic.txt`,
`replanning_value_synthetic.txt`). One real-price run exists (1,035 days, `appliances_full_real_prices.txt`)
but predates a solar-timing fix and is being rerun.

## Safety and reliability, in practice

- The optimiser's plan is never executed unverified; a failed check gives the fallback plan.
- Prices older than 36 hours, with missing hours or with implausible values, force the fallback.
- A request over 500 characters is refused; a model's reply must be valid JSON whose numbers
  appear in the user's text, or it is discarded.
- A repeated request with the same `Idempotency-Key` returns the stored answer instead of
  planning twice; another API key can never replay or replan your plan.
- The audit log holds numbers and rule names only: no keys, no request text.

## Known limits

- Several hosts or replicas are not supported: the rate limit, idempotency keys and plans are in memory by default, or in one local SQLite file (`WATTMAGENT_STATE_FILE`) shared by workers on one host.
- Base load is synthetic; cost figures use wholesale prices unless a tariff file is given.
- Household plans through the API cover cycles, tank and battery; the heat pump, solar and hourly replanning are command-line and backtest only.
- Appliance results are synthetic or assumption-based; no real forecast source is wired in.
- The image can install from a hash-checked lockfile and a pinned base image, but neither is committed yet (`docs/deploy.md`).

## Documentation

`docs/architecture.md` (modules and decisions), `docs/optimiser.md`, `docs/safety.md`,
`docs/agent.md` (language backends), `docs/replanning.md`, `docs/api.md`,
`docs/observability.md`, `docs/web-ui.md`, `docs/deploy.md`, `docs/data.md`, `docs/tariff.md`,
`docs/results.md`, `docs/appliances.md`, `docs/local-models.md`, `docs/home-assistant.md`, `docs/control.md` (the plan from advice to control), `docs/accounts.md` (users and sign-in), `docs/runbook.md`, `docs/demo.md` (a walkthrough), `docs/portfolio.md` (what this shows and what it does not), and the open work in `docs/production-checklist.md`.

## Data credit

Code licence: MIT (see `LICENSE`). The data below has its own terms.

Price data: Bundesnetzagentur | SMARD.de, licensed CC BY 4.0.

Weather data: [Open-Meteo.com](https://open-meteo.com), licensed CC BY 4.0.

## Rules this repository follows

- Every number in this README comes from a script in this repository.
- External calls sit behind interfaces; unit tests use fakes and need no network.
- Simulated and synthetic results are always labelled as such.
