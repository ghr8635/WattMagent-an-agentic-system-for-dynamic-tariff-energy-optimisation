# What this project shows, and what it does not

## In one paragraph

WattMagent plans when a household should use electricity on German day-ahead prices. A
deterministic optimiser (a mixed-integer linear programme) makes the decisions. Language, by
default rules and optionally a model, is only the interface. An independent verifier gates every
plan, a safe fallback and an audit log back it up, and a small web page, a Home Assistant advice
publisher and a deployment kit sit around it. It has never controlled a real device.

## Design decisions worth talking about

- **The model never decides.** It may propose a parse or word an explanation; its output is
  validated, and numbers it invents are rejected. The default needs no model at all.
- **Verify, then fail closed.** The verifier re-checks every plan with separate code. If it fails,
  or the prices are stale, the plan is the run-immediately fallback, not a guess.
- **Honesty in the output.** Every figure carries its basis: wholesale price only, assumed
  appliance figures, planned not measured. A test checks that the page says so. No household
  saving is claimed anywhere.
- **Advice, not control.** The Home Assistant integration publishes advice and calls no service.
  It is a dry run unless configured otherwise, has a kill switch, runs each slot once and never
  replaces a valid advice with a worse one.
- **Boring web page.** Plain HTML, CSS and JavaScript, a strict Content-Security-Policy with no
  inline code, text set only as text, the API key held in browser memory.
- **Tests that can fail.** Safety rules were checked by deliberately breaking the code and
  confirming a test fails (mutation checks). Real bugs were found by CI or by running the thing,
  not by reading: a race at SQLite start-up, a parser that dropped "between 7pm and midnight",
  and a start-up crash when only the publisher's Home Assistant settings were set.

## Numbers, with what they mean

| Claim | Basis | Read it as |
|---|---|---|
| EV charging cost 32.9% below charging at once; 41.5% with a home battery at zero wear cost | real SMARD day-ahead prices, 1,004 days; synthetic base load; fees and taxes ignored | a backtest on spot prices, not household savings; the battery figure depends strongly on an assumed wear cost |
| Whole household: -9.0% without a battery, -27.3% with a heat pump and 10 kWh battery | **synthetic** prices and weather, 364 days, assumed appliances, perfect price foresight | an illustration of the method, not a market result |
| Hourly replanning wins back about 85% of the persistence-forecast regret | **synthetic** weather, 119 days | a property of the method on synthetic data |

Sources and caveats: `docs/results.md` and `docs/results/`. A real-price household run exists but
predates a solar-timing fix and has not been rerun.

## What is not done

No real device control; no real weather forecast; no measured consumption verified against a real
Home Assistant; no run on a real host; the lockfile and base-image pin are supported but not
committed; no load numbers; several hosts are not supported. The full list is
`docs/production-checklist.md`.

## Short descriptions you can adapt

These are statements the repository supports. Keep the qualifiers.

- Built an agentic energy-planning system in Python: a deterministic MILP optimiser (SciPy/HiGHS)
  decides, a rules-based or optional LLM language layer only parses and explains, and an
  independent verifier with a safe fallback gates every plan.
- Backtested EV charging on 1,004 days of real German day-ahead prices (32.9% below immediate
  charging on spot prices, a backtest and not a household saving) and a whole-household model on
  synthetic data.
- Shipped a FastAPI service with key auth, rate limiting, idempotency, SQLite shared state,
  Prometheus metrics and alert rules (promtool tests in CI), a container smoke test and an image
  scan step in CI, and a rollback script tested against a stub.
- Added a dependency-free web UI with a strict CSP, a read-only Home Assistant history client and
  a scheduled advice publisher (dry run by default, kill switch, one run per slot).
- Wrote the safety-relevant code test-first and checked the tests by breaking the code on purpose.

## Questions this should survive

- *Why not let the model plan?* It cannot be verified; a solver can, and a wrong plan costs money.
- *What stops a bad plan reaching a device?* Nothing reaches a device; advice only. For advice, the
  verifier and fallback.
- *How do you know the savings are real?* They are not claimed: the real-price result is a spot
  price backtest with named assumptions.
- *What would you do next?* Run the dry-run publisher for weeks on a real instance, read the log,
  compare measured consumption with the plan, then decide about control.
