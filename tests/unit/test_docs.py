"""The documentation: links and files it names exist, and the headline numbers match the README."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
README = (ROOT / "README.md").read_text("utf-8")
DOCS = sorted((ROOT / "docs").glob("*.md"))


def local_targets(text: str) -> list[str]:
    links = re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text)
    return [t for t in links if not re.match(r"[a-z]+:", t)]


@pytest.mark.parametrize("path", [ROOT / "README.md", *DOCS], ids=lambda p: p.name)
def test_markdown_links_point_at_files_that_exist(path: Path) -> None:
    for target in local_targets(path.read_text("utf-8")):
        assert (path.parent / target).exists(), f"{path.name} links to missing {target}"


def test_the_readme_names_only_documents_that_exist() -> None:
    for name in re.findall(r"`(docs/[A-Za-z0-9_./-]+\.md)`", README):
        assert (ROOT / name).exists(), name
    for name in re.findall(r"`((?:scripts|config|deploy)/[A-Za-z0-9_./-]+\.[a-z]+)`", README):
        assert (ROOT / name).exists(), name


def test_the_readme_pictures_exist_and_are_labelled_synthetic() -> None:
    pictures = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", README)
    assert pictures and all((ROOT / p).exists() for p in pictures)
    assert "invented" in README.split("![The web page", 1)[1][:900].lower()  # the caption says so
    for name in ("ui-light.png", "ui-dark.png", "ui-phone.png"):
        assert (ROOT / "docs" / "img" / name).stat().st_size > 10_000


def test_the_readme_documentation_list_covers_every_doc() -> None:
    section = README.split("## Documentation", 1)[1].split("\n## ", 1)[0]
    missing = [d.name for d in DOCS if f"docs/{d.name}" not in section]
    assert not missing, f"not listed in the README documentation section: {missing}"


def test_the_portfolio_numbers_are_the_readme_numbers() -> None:
    portfolio = (ROOT / "docs" / "portfolio.md").read_text("utf-8")
    for number in ("32.9%", "41.5%", "27.3%", "9.0%", "1,004"):
        assert number in portfolio and number in README, number
    assert "85%" in portfolio and "85%" in README


def test_the_portfolio_does_not_claim_household_savings() -> None:
    portfolio = " ".join((ROOT / "docs" / "portfolio.md").read_text("utf-8").split())
    assert "not household savings" in portfolio and "No household saving is claimed" in portfolio
    for banned in ("you will save", "saves you", "guaranteed"):
        assert banned not in portfolio.lower()


def test_the_demo_commands_use_files_that_exist() -> None:
    demo = (ROOT / "docs" / "demo.md").read_text("utf-8")
    for name in re.findall(
        r"(?:python|Copy-Item) (?:-m )?((?:scripts|config)/[A-Za-z0-9_./-]+)", demo
    ):
        assert (ROOT / name).exists(), name
    assert "config/publisher.example.toml" in demo and "scripts/demo_prices.py" in demo


def test_every_stated_labelled_case_count_matches_the_case_list() -> None:
    from wattmagent.graph.eval_cases import CASES

    texts = {p.name: p.read_text("utf-8") for p in [ROOT / "README.md", *DOCS]}
    found = [
        (name, int(n))
        for name, text in texts.items()
        for n in re.findall(r"\b(\d+)\s+labelled\b", text)
    ]
    assert found, "no stated counts found; the check would pass for nothing"
    wrong = [(name, n) for name, n in found if n != len(CASES)]
    assert not wrong, f"stale counts (the list has {len(CASES)}): {wrong}"
