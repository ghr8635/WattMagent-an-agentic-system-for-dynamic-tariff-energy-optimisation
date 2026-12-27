"""CLI: ``python -m wattmagent.control --household config/households/example_battery.toml``.

Runs the SIMULATED household twice (optimiser and run-at-once) on fake users and prints the
comparison. Everything is simulated; see ``docs/control.md``.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from wattmagent.appliances.household import load_household
from wattmagent.control.simulation import compare, fake_users, format_comparison
from wattmagent.data.prices import PricePoint, load_csv, synthetic_prices


def main() -> None:
    p = argparse.ArgumentParser(description="Simulated household: optimiser vs run-at-once")
    p.add_argument("--household", type=Path, required=True, help="household TOML file")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--csv", type=Path, help="CSV with columns timestamp,price_eur_mwh")
    src.add_argument("--synthetic", action="store_true", help="seeded synthetic prices (default)")
    p.add_argument("--days", type=int, default=14, help="days to simulate")
    p.add_argument("--seed", type=int, default=1, help="seed for fake users (and synthetic prices)")
    p.add_argument("--first-day", type=date.fromisoformat, default=date(2026, 3, 9))
    p.add_argument("--no-car-chance", type=float, default=0.2, help="chance of a day without a car")
    p.add_argument("--json", type=Path, help="also write the numbers to this file")
    args = p.parse_args()
    if args.days < 2:
        p.error("--days must be at least 2 (the last day never has a car, so visits can finish)")

    household = load_household(args.household)
    if args.csv:
        prices: list[PricePoint] = load_csv(args.csv)
        label = f"price file {args.csv.name} (provenance is up to you; see docs/data.md)"
    else:
        start = datetime(
            args.first_day.year, args.first_day.month, args.first_day.day, tzinfo=UTC
        ) - timedelta(days=1)
        prices = synthetic_prices(start, args.days + 4, args.seed)
        label = f"SYNTHETIC (seed {args.seed}), not market data"

    days = fake_users(args.first_day, args.days, args.seed, car_chance=1.0 - args.no_car_chance)
    c = compare(household, prices, days)
    print(format_comparison(c, price_source=label, days=args.days, seed=args.seed))
    if args.json:
        o, b = c.optimised, c.baseline
        out = {
            "simulated": True,
            "household": household.name,
            "price_source": label,
            "days": args.days,
            "seed": args.seed,
            "saving_eur": c.saving_eur,
            "saving_pct": c.saving_pct,
            "optimised": _numbers(o),
            "baseline": _numbers(b),
        }
        args.json.write_text(json.dumps(out, indent=2), encoding="utf-8")


def _numbers(r: object) -> dict[str, object]:
    keys = [
        "household_eur",
        "ev_eur",
        "total_eur",
        "tank_cold_hours",
        "unfinished_cycles",
        "car_visits",
        "car_target_missed",
        "blocked_commands",
        "refused_commands",
        "fallback_plans",
        "junk_requests",
        "junk_accepted",
    ]
    return {k: getattr(r, k) for k in keys}


if __name__ == "__main__":
    main()
