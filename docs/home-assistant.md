# Home Assistant: advice mode

WattMagent can hand a verified appliance plan to Home Assistant as **advice**. A person sees
"start the dishwasher at 03:00, about 0.08 EUR cheaper" and decides. **Nothing is switched
automatically**: this integration calls no Home Assistant service, and a test checks that.

Status: built and tested against a small fake server over real HTTP
(`tests/unit/test_homeassistant.py`). **Not yet run against a real Home Assistant**: how a real
instance treats these calls is unverified.

## What it publishes

Two calls per plan, nothing else (the client refuses any other path, entity or event):

| Call | Purpose |
|---|---|
| `POST /api/states/sensor.wattmagent_advice` | the advice as a sensor: state `ready`, `fallback` or `no_plan`, the plan in the attributes |
| `POST /api/events/wattmagent_advice` | the same content as an event, for automations that react to a new plan |

Attributes: `items` (one per appliance cycle with `start_at`, `end_at`, `energy_kwh`, `cost_eur`,
`saving_eur`, `expires_at`; and hour lists for the home battery and hot-water tank),
`valid_until`, `decision`, `message`, `request_id` (the same id as in the audit log),
`price_basis`, `generated_at`, `mode: advice`, `actuation: false`.

- `ready`: the optimised plan, verified.
- `fallback`: the safe default (every appliance starts as early as its window allows) because
  prices were stale or the plan failed verification. Do not present it as a saving.
- `no_plan`: the request could not be planned (a question or an error); no items.
- **Every item expires.** Advice whose `expires_at` has passed must not be acted on.
  `valid_until` is the latest of them.

## Safety rules (each is tested)

- **Dry run by default.** Nothing is sent without `--publish`.
- Only `sensor.wattmagent_*` entities and `wattmagent_*` events can be written, so it cannot
  overwrite another device's state or fire another event.
- No redirect is followed (it could carry the token elsewhere), requests time out after 10 s,
  and the connection ignores proxy settings (Home Assistant is normally on the local network).
- The token comes from the environment only, is never in an argument, a log line, an error message
  or what is sent in the body, and is hidden in `repr`.
- A failed publish exits non-zero and says what failed, without the token.

## Use

In Home Assistant: your profile page, *Security*, *Long-lived access tokens*, create one. Then,
with the WattMagent API running and one of its keys:

```powershell
$env:WATTMAGENT_ADVICE_API_KEY = "<one of your API keys>"
$env:WATTMAGENT_HA_URL = "http://homeassistant.local:8123"
$env:WATTMAGENT_HA_TOKEN = "<the long-lived token>"

# 1. dry run: shows the plan and the two calls it would make, sends nothing
python -m wattmagent.integrations.homeassistant --text "run the dishwasher before 8pm"

# 2. really publish
python -m wattmagent.integrations.homeassistant --text "run the dishwasher before 8pm" --publish
```

`--from-file answer.json` uses a saved answer of `POST /v1/plans` instead of asking the API.
The household must be configured on the API (`WATTMAGENT_HOUSEHOLD_FILE`, see
`docs/appliances.md`). Plain `http://` is normal on a home network; use `https://` if Home
Assistant is reachable from elsewhere.

## Example automation (not tested against a real Home Assistant)

```yaml
automation:
  - alias: WattMagent advice
    trigger:
      - platform: event
        event_type: wattmagent_advice
    condition:
      - condition: template
        value_template: "{{ trigger.event.data.state == 'ready' }}"
    action:
      - service: notify.mobile_app_YOUR_PHONE   # your own notify service
        data:
          title: "WattMagent"
          message: "{{ trigger.event.data.message }}"
```

## Limits and open points

- **Not run against a real Home Assistant.** As far as I know, states created through the REST
  API are not restored after a Home Assistant restart; republish after a restart (unverified).
- No schedule: run the command yourself, or from a task scheduler (Windows Task Scheduler, cron).
  A scheduled publisher inside the service is not built.
- The advice covers appliance cycles, the home battery and the hot-water tank. The EV plan, the
  heat pump and solar are not published (the heat pump and solar need a verified forecast).
- Plain `http://` sends the token unencrypted on your network.
- Automatic control (switching devices on the plan) is deliberately not built. It would need an
  opt-in, per-device limits, a kill switch and weeks of advice mode to compare plans with what
  people actually did.

## EV charging as advice

An EV request such as "charge to 80% by 7am" becomes an `ev` item in the advice: `action: charge`,
the charging `hours` (timezone-aware, sorted), `target_percent`, `start_percent`, `ready_by`, and up
to three `notes`. **The notes matter:** when the car's current charge is not in the request the
planner assumes 30% and says so, and that note travels with the advice, so a charge plan built on an
assumed starting point is never shown as if it were known. Like the battery and tank, the item
expires at its last charging hour. If the charger cannot reach the target in time, the advice state
is `fallback`, not `ready`. The plan comes from the same optimiser and verifier; nothing starts a
charger. The charging parser reads a start charge and a target in one phrase ("from 60% to 80% by 7am";
a backwards range such as "80% to 60%" is asked about, not guessed) and a window ("between 10pm and
6am"). If the current charge is still not in the text, the 30% assumption and its note remain.

## Reading measured consumption (history, read-only)

Separate from advice mode: the API can read one cumulative energy sensor from Home Assistant
history to show measured use on the web page. It only issues `GET /api/history/period/...`; see
docs/web-ui.md. Unverified against a real instance.

## Scheduled publishing

`python -m wattmagent.integrations.publisher` runs the same advice publisher on a schedule, so a
person does not have to start it. Copy `config/publisher.example.toml`, set the request texts and the
local times (day-ahead prices for tomorrow come out in the early afternoon, so plan shortly after),
then:

```powershell
python -m wattmagent.integrations.publisher --config config/publisher.toml --check   # validate, print schedule
$env:WATTMAGENT_ADVICE_API_KEY = "<one of the API keys>"
python -m wattmagent.integrations.publisher --config config/publisher.toml --once    # what is due now
python -m wattmagent.integrations.publisher --config config/publisher.toml           # keep running
```

It is a **dry run unless the config says `publish = true`** (plans, logs, sends nothing). Rules, each
tested:

- **Kill switch:** while the stop file exists (default `.state/publisher.stop`) nothing is planned or
  sent, and a slot that passes meanwhile is missed, not made up.
- **Each slot runs once.** A state file remembers finished slots, so a restart never repeats one. A
  failed slot is retried up to 3 times, a minute apart, only inside its grace period (default 30
  min); an older slot is dropped, never run late.
- **A valid advice is not overwritten by a worse one:** `fallback` and `no_plan` are sent only when the
  advice already in Home Assistant has expired; `ready` is always sent.
- **Daily cap** on real publishes (default 12). Dry runs are not counted.
- The planning request carries an `Idempotency-Key` made from the slot, so a retry after a lost
  answer does not plan twice.
- Secrets come from the environment only and are never logged. Advice only: no service call.

In Docker, `docker compose -f deploy/compose.yaml --profile publisher up -d publisher` runs it in its
own unprivileged container (copy `config/publisher.example.toml` to `config/publisher.toml` first;
the kill switch is `docker compose exec publisher touch /home/app/data/publisher.stop`).
`deploy/systemd/wattmagent-publisher.service` is an example unit (unverified on a real host).
Verified here: the logic, against fakes, and a dry-run smoke test against a local API. Not verified:
running unattended for days, a real Home Assistant, the systemd unit.
