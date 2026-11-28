"""deploy/deploy.sh against a stub `docker`: health check, record, rollback and refusals.

The stub records every call and decides what is "healthy" from the TAG in its environment, so
the script's own logic is tested. A real host is not: see docs/deploy.md.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX shell"
)

STUB = """#!/usr/bin/env bash
# fake docker: log "<TAG> <args>", fail where the test says so
echo "${TAG:-unset} $*" >> "$STUB_LOG"
case "$1 $2" in
  "compose config") [ -z "${STUB_CONFIG_FAIL:-}" ] || exit 1 ;;
  "compose pull")   [ -z "${STUB_PULL_FAIL:-}" ] || exit 1 ;;
  "compose exec")   case " ${STUB_BAD_TAGS:-} " in *" ${TAG:-unset} "*) exit 1 ;; esac ;;
esac
exit 0
"""


class Sandbox:
    def __init__(self, tmp: Path, with_env: bool = True) -> None:
        self.deploy = tmp / "deploy"
        self.deploy.mkdir()
        shutil.copy(ROOT / "deploy" / "deploy.sh", self.deploy / "deploy.sh")
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text(STUB)
        stub.chmod(0o755)
        if with_env:
            (tmp / ".env").write_text("WATTMAGENT_API_KEYS=x\n")
        self.log = tmp / "calls.log"
        self.log.write_text("")
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def run(self, tag: str | None, **env: str) -> subprocess.CompletedProcess[str]:
        full = {
            "PATH": self.path,
            "STUB_LOG": str(self.log),
            "HEALTH_TRIES": "2",
            "HEALTH_SLEEP": "0",
            **env,
        }
        if tag is not None:
            full["TAG"] = tag
        # our own script and a stub on PATH, not untrusted input
        return subprocess.run(  # noqa: S603
            ["bash", str(self.deploy / "deploy.sh")],  # noqa: S607
            env=full,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    @property
    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    @property
    def last_good(self) -> str | None:
        f = self.deploy / ".last_good_tag"
        return f.read_text().strip() if f.exists() else None


@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    return Sandbox(tmp_path)


def test_a_healthy_deploy_pulls_starts_and_records_the_tag(box: Sandbox) -> None:
    r = box.run("0.2.0")
    assert r.returncode == 0 and "deployed 0.2.0" in r.stdout
    assert box.last_good == "0.2.0"
    kinds = [c.split(" ", 1)[1] for c in box.calls]
    assert (
        kinds.index("compose config -q")
        < kinds.index("compose pull api")
        < kinds.index("compose up -d api caddy")
    )
    assert all(c.startswith("0.2.0 ") for c in box.calls)  # every call saw the new tag


def test_an_unhealthy_deploy_rolls_back_to_the_last_good_tag(box: Sandbox) -> None:
    assert box.run("0.1.0").returncode == 0
    box.log.write_text("")
    r = box.run("0.2.0", STUB_BAD_TAGS="0.2.0")
    assert r.returncode == 1
    assert (
        "health check failed for 0.2.0" in r.stderr and "rolled back to 0.1.0 (healthy)" in r.stderr
    )
    assert box.last_good == "0.1.0"  # the bad tag is never recorded
    ups = [c for c in box.calls if " up -d " in c]
    assert ups == ["0.2.0 compose up -d api caddy", "0.1.0 compose up -d api"]


def test_a_rollback_that_is_also_unhealthy_says_so(box: Sandbox) -> None:
    assert box.run("0.1.0").returncode == 0
    r = box.run("0.2.0", STUB_BAD_TAGS="0.2.0 0.1.0")
    assert r.returncode == 1 and "NOT healthy either" in r.stderr
    assert box.last_good == "0.1.0"


def test_a_first_deploy_that_fails_has_nothing_to_roll_back_to(box: Sandbox) -> None:
    r = box.run("0.1.0", STUB_BAD_TAGS="0.1.0")
    assert r.returncode == 1 and "nothing to roll back to" in r.stderr
    assert box.last_good is None
    assert [c for c in box.calls if " up -d " in c] == ["0.1.0 compose up -d api caddy"]


def test_the_health_check_retries_before_giving_up(box: Sandbox) -> None:
    box.run("0.1.0", STUB_BAD_TAGS="0.1.0", HEALTH_TRIES="5")
    assert len([c for c in box.calls if " exec " in c]) == 5


@pytest.mark.parametrize("tag", ["", "a b", "../x", "v1;rm -rf", "x/y", "$(id)", "a\nb"])
def test_a_tag_that_could_do_harm_is_refused_before_anything_runs(box: Sandbox, tag: str) -> None:
    r = box.run(tag)
    assert r.returncode in (1, 2) and box.calls == [] and box.last_good is None


def test_a_missing_tag_is_refused(box: Sandbox) -> None:
    r = box.run(None)
    assert r.returncode != 0 and "set TAG" in r.stderr and box.calls == []


def test_a_missing_env_file_stops_the_deploy_before_docker(tmp_path: Path) -> None:
    sandbox = Sandbox(tmp_path, with_env=False)
    r = sandbox.run("0.2.0")
    assert r.returncode == 2 and ".env" in r.stderr and sandbox.calls == []


def test_a_broken_compose_file_changes_nothing(box: Sandbox) -> None:
    r = box.run("0.2.0", STUB_CONFIG_FAIL="1")
    assert r.returncode == 2 and "nothing was changed" in r.stderr
    assert box.calls == ["0.2.0 compose config -q"]  # no pull, no up


def test_a_failed_pull_stops_before_the_running_version_is_touched(box: Sandbox) -> None:
    r = box.run("0.2.0", STUB_PULL_FAIL="1")
    assert r.returncode != 0
    assert not any(" up -d " in c for c in box.calls) and box.last_good is None
