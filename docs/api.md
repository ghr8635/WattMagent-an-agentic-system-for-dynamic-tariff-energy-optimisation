# API

Run it (keys are your own random strings of 16+ characters). Live prices from SMARD need no file:

```powershell
$env:WATTMAGENT_API_KEYS = "<key1>,<key2>"
$env:WATTMAGENT_PRICE_SOURCE = "smard"
python -m uvicorn --factory wattmagent.api.app:create_app --port 8000
```

Or plan on a price file you converted yourself:

```powershell
$env:WATTMAGENT_API_KEYS = "<key1>,<key2>"
$env:WATTMAGENT_PRICE_CSV = "data\prices_hourly_utc.csv"
python -m uvicorn --factory wattmagent.api.app:create_app --port 8000
```

The app refuses to start without keys, or with `WATTMAGENT_PRICE_SOURCE=csv` (the default)
and no price file. The language backend is
`rules` unless `WATTMAGENT_LANGUAGE_BACKEND=llm`.

## Endpoints

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /healthz` | none | the process is up |
| `GET /readyz` | none | 200 if prices are present, fresh and cover the next 24 h, else 503 with reasons |
| `POST /v1/plans` | `X-API-Key` or `Authorization: Bearer` | body `{"text": "90% by 6:30, not before 22:00"}` (1-500 characters); a planned answer carries a `plan_id`; an EV answer's `facts` carry `charge_windows` (local text) and `charge_at` (timezone-aware ISO hours) |
| `POST /v1/plans/{plan_id}/replan` | `X-API-Key` or `Authorization: Bearer` | body `{"current_percent": 55, "battery_percent": 40}` (battery optional); see docs/replanning.md |

User accounts, sign-in and the per-user household are in `docs/accounts.md`.

`POST /v1/plans` answers 200 with `status` `planned` or `needs_input` (the questions are in
`message`), 422 for an unusable request (`status: error`, or a malformed body), 401 for a
missing or wrong key, 429 with `Retry-After` when the limit is exceeded, 409 for an
idempotency conflict, 503 when prices cannot be read. The body of a plan holds the
explanation, the decision (`optimised` or `fallback`), whether the request was satisfied,
the facts behind the explanation and the request id. The agent's internal trace is not
returned.

## Appliance requests

With `WATTMAGENT_HOUSEHOLD_FILE` set to a household TOML (see `docs/appliances.md`), the same
`POST /v1/plans` also understands requests about the household's cycle appliances:

```bash
curl -s -X POST localhost:8000/v1/plans -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"text": "run the dishwasher before 8pm and the washing machine by noon"}'
```

- The answer lists, per appliance, the start and finish (with "today"/"tomorrow"), the window it
  was planned in, its energy and its cost against starting at the window's start. Costs are
  omitted when prices are stale or incomplete, and the plan then starts every appliance as early
  as its window allows (the same fallback as for the car).
- A request about the car **or** the appliances, not both: a mixed request gets a question back.
- The same safety rules apply: independent verifier, price-freshness check, one audit record per
  request (counts and a fingerprint only; appliance names stay out of the log).
- The answer's `facts` carry timezone-aware `start_at` and `end_at` for programs (and `charge_at`, `discharge_at`, `tank_heating_at` for the battery and tank); `docs/home-assistant.md` turns them into advice for Home Assistant.
- No `plan_id`, and so no replanning: that exists only for the car. No language model is used.
- A request names cycles only, but if the household has a **hot-water tank or a home battery**
  they are planned in the same day (neither needs weather) and the answer adds `battery`
  (charge and discharge hours) and `tank_heating_hours`. The battery is assumed to start half
  full and must end the day no emptier; its wear cost and the tank's comfort band come from the
  household file and catalogue (assumptions). The **heat pump and solar are left out**: they need
  a weather forecast, and the forecast feed is not verified yet. The battery is planned on prices
  alone, so it does not use any solar surplus here.
- A time with no cue word (`at 6pm`) is a deadline, a bare number is a 24-hour time (`half past
  five` is 05:30), and off-the-hour times are rounded to stay inside what was asked.
- A bad or unreadable household file stops the service at start-up with a clear message.

## Behaviour worth knowing

- **Order of checks:** key, rate limit, body, idempotency, agent.
- **Request ID:** `X-Request-ID` on every response. A client-sent id is kept if it is up
  to 64 characters of letters, digits, `.`, `_`, `-`; otherwise a new one is generated. The id
  is also written to the audit record.
- **Idempotency:** send `Idempotency-Key` (8-128 characters). A repeat with the same key and
  text returns the stored answer with `Idempotent-Replay: true` and does not plan again. The
  same key with different text is 409. Entries live 24 h. A replay keeps the original
  body, including its original `request_id`.
- **Logs** (`WATTMAGENT_LOG_FORMAT=text|json`, `WATTMAGENT_LOG_LEVEL`) carry request id, method,
  path, status, duration in ms and a short key id, one line per request; never keys, request
  text or prices. Metrics are at `GET /metrics`, see docs/observability.md.
- **Live prices** (`smard`): fetched at most every `WATTMAGENT_PRICE_REFRESH_S` seconds
  (default 900). The age that counts is when *we* fetched. If SMARD cannot be reached, the
  previous prices keep being served with their old fetch time, so after 36 h the freshness
  check forces the safe fallback. A missing hour is caught the same way: `/readyz` stays
  "not ready" until the feed covers the next 24 h. A refresh waits on a lock, so requests
  arriving during a refresh wait for it (at most the 10 s fetch timeout per file).
- **State:** by default the rate limit, idempotency keys and plans are in memory, per process.
  Set `WATTMAGENT_STATE_FILE` to a writable path and all three live in one SQLite file instead:
  they survive restarts and several worker processes on **one host** count together (immediate
  write transactions, so only one worker is ever first for a key). It is not for several hosts
  (SQLite over a network file system is unsafe); that needs a real database or Redis. A database
  error fails the request with a 500 rather than skipping a check. The file holds plan details,
  never keys or request text: keep it on a private volume.
- **Limits of this version:** Base load is synthetic. With the `csv` source,
  prices come from a file whose modification time stands in for the fetch time, which
  re-converting an old export can fake; the `smard` source records the real fetch time.

## Web page routes

| Route | Key needed | Purpose |
|---|---|---|
| `GET /ui`, `/ui/app.js`, `/ui/style.css` | no | The page. It carries no data and no key. |
| `GET /v1/ui/day?day=today\|tomorrow` | yes | The household's local day, planned: prices, schedule, planned energy per hour, cost, labels. 404 without a household or (for tomorrow) without published prices; 422 for another `day`. |
| `GET /v1/ui/consumption?day=today\|tomorrow` | yes | Measured energy per hour (kWh) from Home Assistant history for the same local day; `null` for hours that are not over or have no reading. 404 if not configured, 502 if Home Assistant cannot be read. |
| `GET /v1/ui/decisions?limit=20` | yes | Recent audit records, newest first, only a fixed set of fields (1-100 rows). |

The data routes use the same key check and rate limit as the plan routes. The view is cached per
day, hour and price fetch, so reloading the page does not solve again. Building a view writes no
audit record: nothing is executed. `WATTMAGENT_UI_BANNER` sets a line shown at the top of the page
(used to label demo data).
