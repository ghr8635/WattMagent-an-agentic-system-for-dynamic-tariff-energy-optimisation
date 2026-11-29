"""Capture screenshots of the web page for the README, from a RUNNING API.

    python scripts/ui_screenshots.py --url http://127.0.0.1:8000 --key <api key> --out docs/img

Needs Playwright (``pip install playwright && playwright install chromium``). Run the API on
SYNTHETIC prices (scripts/demo_prices.py) with WATTMAGENT_UI_BANNER set, so the banner that labels
the data as invented is in every picture. It first sends two plan requests so the decision log is
not empty, then saves a light, a dark and a phone-width view.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REQUESTS = ("run the dishwasher by 10pm", "run the washing machine before 6pm")
VIEWS = (
    ("ui-light.png", 1100, "light"),
    ("ui-dark.png", 1100, "dark"),
    ("ui-phone.png", 390, "light"),
)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--key", required=True)
    ap.add_argument("--out", type=Path, default=Path("docs/img"))
    args = ap.parse_args()
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "install Playwright first: pip install playwright && playwright install chromium",
            file=sys.stderr,
        )
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name, width, scheme in VIEWS:
            page = browser.new_context(
                viewport={"width": width, "height": 900},
                color_scheme=scheme,  # type: ignore[arg-type]
            ).new_page()
            problems: list[str] = []
            page.on(
                "console", lambda m, acc=problems: acc.append(m.text) if m.type == "error" else None
            )
            page.on("pageerror", lambda e, acc=problems: acc.append(str(e)))
            page.goto(f"{args.url}/ui")
            page.fill("#key", args.key)
            page.click("#key-form button")
            page.wait_for_selector("#chart-price svg", timeout=15000)
            if name == VIEWS[0][0]:
                for text in REQUESTS:
                    page.fill("#chat-text", text)
                    page.click("#chat-form button")
                    page.wait_for_function(
                        "document.querySelectorAll('#chat-log .msg:not(.me)').length >= "
                        f"{REQUESTS.index(text) + 1}",
                        timeout=15000,
                    )
            page.wait_for_function(
                "!document.querySelector('#decisions tbody td[colspan]')", timeout=15000
            )
            page.screenshot(path=str(args.out / name), full_page=True)
            print(f"{name}: saved" + (f", page problems: {problems}" if problems else ""))
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
