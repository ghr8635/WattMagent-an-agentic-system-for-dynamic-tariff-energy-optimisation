# A walkthrough you can run in about ten minutes

Everything here uses **invented prices** and the example households. Nothing is connected to a
real home, a real price feed or Home Assistant. Commands are for PowerShell in the project folder
with the virtual environment active (`python -m pip install -e ".[dev,api]"` once; if the extras
are named differently, check `pyproject.toml`).

## 1. Start the API with demo data

```powershell
python scripts/demo_prices.py data/demo_prices.csv        # yesterday, today and tomorrow, invented
$env:WATTMAGENT_API_KEYS = "demo-key-please-change-1234567890"
$env:WATTMAGENT_PRICE_CSV = "data/demo_prices.csv"
$env:WATTMAGENT_HOUSEHOLD_FILE = "config/households/example_battery.toml"
$env:WATTMAGENT_UI_BANNER = "SYNTHETIC DEMO DATA, not real prices"
uvicorn wattmagent.api.app:create_app --factory
```

Open http://127.0.0.1:8000/ui, paste the key into the box at the top and press **Connect**.

## 2. Read the page

- **The day:** `optimised` means the plan passed the independent verifier. The two bills are the
  plan and "everything started at once"; the difference is a model figure, not a savings claim.
- **Price chart:** shaded hours are the hours the plan uses energy; the dashed line is "now".
- **Timeline and energy:** one row per appliance, the hot-water tank and the battery. The bars are
  *planned*. Nothing here is measured.
- **Recent decisions:** the audit log: decision, verifier result, cost, reasons.

## 3. Ask in plain language

Type into the request box (the answer appears below it, the charts reload):

| You type | What to look for |
|---|---|
| `run the dishwasher by 10pm` | a start time in a cheap hour, the cost and the cost if started at once |
| `run the dishwasher between 7pm and midnight` | a window of 7pm to midnight (the earliest start is honoured) |
| `washing machine and dishwasher before 6pm` | both planned, in one answer |
| `make me a sandwich` | no plan: it asks for what it needs instead of guessing |

A request is planned over the **next 24 hours**; the timeline plans the household file's
**calendar day**. They are separate, so start times can differ. The page says so.

## 4. Watch the safety fallback

Make the demo prices look old and reload the page:

```powershell
(Get-Item data\demo_prices.csv).LastWriteTime = (Get-Date).AddDays(-3)
```

The file's modification time is the "fetched at" time. Prices older than 36 hours force the safe
fallback: the page shows `fallback`, the reasons say the prices are stale, and the plan is "run
immediately". Run `python scripts/demo_prices.py data/demo_prices.csv` again to recover.

## 5. Scheduled advice, as a dry run

```powershell
Copy-Item config/publisher.example.toml config/publisher.toml
python -m wattmagent.integrations.publisher --config config/publisher.toml --check
$env:WATTMAGENT_ADVICE_API_KEY = "demo-key-please-change-1234567890"
python -m wattmagent.integrations.publisher --config config/publisher.toml --once
```

`--check` prints the schedule and says `DRY RUN`. Edit a job's time to the current minute and run
`--once` to see a slot run (it plans and logs, and sends nothing). Run it again in the same minute:
nothing happens, because each slot runs once. To try the kill switch create `.state/publisher.stop`
and run it again: it plans nothing.

## 6. The backtests

The commands that produce every number in the README are in the "Run it" section of the README.
The results are in `docs/results.md`; the synthetic ones are labelled as such.

## What this does not show

Real prices from a live feed, a real Home Assistant, measured consumption, a real host, or any
household saving. See `docs/portfolio.md` and `docs/production-checklist.md`.
