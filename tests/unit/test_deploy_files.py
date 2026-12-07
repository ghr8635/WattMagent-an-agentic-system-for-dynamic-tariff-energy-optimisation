"""The deployment files: the Dockerfile with and without a lockfile, and what compose wires up."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "deploy" / "Dockerfile").read_text("utf-8")
COMPOSE = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text("utf-8"))
needs_sh = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("sh") is None, reason="needs a POSIX shell"
)


def install_step() -> str:
    m = re.search(r"^RUN (python -m venv /opt/venv.*?\n {7}fi)\n", DOCKERFILE, re.S | re.M)
    assert m, "the install step of the Dockerfile changed shape"
    return m.group(1).replace("\\\n", " ")


def run_install(tmp_path: Path, with_lock: bool) -> tuple[list[str], str]:
    """Run the Dockerfile's own install step with a pip that only writes down what it was asked."""
    (tmp_path / "bin").mkdir()
    pip = tmp_path / "bin" / "pip"
    pip.write_text(f'#!/bin/sh\necho "pip $@" >> {tmp_path}/calls\n')
    pip.chmod(0o755)
    if with_lock:
        (tmp_path / "requirements.lock").write_text("x==1 --hash=sha256:00\n")
    step = (
        install_step()
        .replace("python -m venv /opt/venv", "true")
        .replace("/opt/venv/bin/pip", str(pip))
    )
    # our own text from the repository, not untrusted input
    done = subprocess.run(  # noqa: S603
        ["sh", "-ec", step],  # noqa: S607
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return (tmp_path / "calls").read_text().splitlines(), done.stdout


@needs_sh
def test_with_a_lockfile_every_dependency_is_hash_checked_then_the_project_is_added(
    tmp_path: Path,
) -> None:
    calls, out = run_install(tmp_path, with_lock=True)
    assert calls == [
        "pip install --no-cache-dir --require-hashes -r requirements.lock",
        "pip install --no-cache-dir --no-deps .",
    ]
    assert "locked" in out


@needs_sh
def test_without_a_lockfile_the_build_still_works_and_says_it_is_not_reproducible(
    tmp_path: Path,
) -> None:
    calls, out = run_install(tmp_path, with_lock=False)
    assert calls == ["pip install --no-cache-dir ."] and "no requirements.lock" in out


def test_the_lockfile_is_copied_only_if_it_exists_and_never_excluded() -> None:
    assert "LICENSE requirements.loc[k] ./" in DOCKERFILE  # a glob that may match nothing
    assert "requirements.lock" not in (ROOT / ".dockerignore").read_text("utf-8")


def test_both_stages_use_the_same_overridable_base_image() -> None:
    assert re.search(r"^ARG BASE_IMAGE=python:3\.12-slim$", DOCKERFILE, re.M)
    assert DOCKERFILE.count("FROM ${BASE_IMAGE}") == 2 and "FROM python:" not in DOCKERFILE


def test_the_refresh_workflow_makes_a_lockfile_for_the_image_platform() -> None:
    wf = (ROOT / ".github" / "workflows" / "refresh-pins.yaml").read_text("utf-8")
    assert (
        "--generate-hashes" in wf and "--python-platform linux" in wf and "requirements.lock" in wf
    )


def test_the_container_runs_unprivileged_and_the_publisher_shares_the_api_limits() -> None:
    for name in ("api", "publisher"):
        svc = COMPOSE["services"][name]
        assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"], name
        assert svc["security_opt"] == ["no-new-privileges:true"], name
    pub = COMPOSE["services"]["publisher"]
    assert pub["profiles"] == ["publisher"]  # off unless asked for
    assert pub["command"][:3] == ["python", "-m", "wattmagent.integrations.publisher"]
    assert any(
        a.startswith("--api-url=http://api:8000") for a in pub["command"]
    )  # inside the network
    assert (
        "../config:/home/app/config:ro" in pub["volumes"]
        and "../config:/home/app/config:ro" in COMPOSE["services"]["api"]["volumes"]
    )


def test_the_publisher_state_lives_on_the_data_volume_and_its_config_is_read_only() -> None:
    cmd = COMPOSE["services"]["publisher"]["command"]
    assert (
        "--state=/home/app/data/publisher.json" in cmd
        and "--stop-file=/home/app/data/publisher.stop" in cmd
    )
    assert "audit:/home/app/data" in COMPOSE["services"]["publisher"]["volumes"]


def test_the_caddyfile_limits_the_body_hides_metrics_and_the_server_name() -> None:
    text = (ROOT / "deploy" / "Caddyfile").read_text("utf-8")
    assert re.search(r"request_body\s*\{\s*max_size 256KB\s*\}", text)
    assert "header -Server" in text and re.search(r"handle /metrics \{\s*respond 404", text)


def test_ci_validates_the_caddyfile_and_the_compose_file() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yaml").read_text("utf-8")
    assert "caddy validate" in ci and "docker compose -f deploy/compose.yaml config -q" in ci


def test_the_env_example_lists_the_home_assistant_settings_commented_out() -> None:
    env = (ROOT / ".env.example").read_text("utf-8")
    for name in (
        "WATTMAGENT_HA_URL",
        "WATTMAGENT_HA_TOKEN",
        "WATTMAGENT_HA_ENERGY_ENTITY",
        "WATTMAGENT_ADVICE_API_KEY",
    ):
        assert re.search(rf"^# {name}=", env, re.M), name  # present, but off by default


def test_the_security_upgrade_layer_cannot_be_served_from_a_stale_build_cache() -> None:
    """A cached 'apt-get upgrade' layer once hid a fixed OpenSSL finding from the image scan."""
    final = DOCKERFILE.split("\nFROM ${BASE_IMAGE}\n", 1)[1]
    arg = final.index("ARG APT_REFRESH")
    run = final.index('RUN echo "apt refresh: ${APT_REFRESH}"')
    assert arg < run < final.index("apt-get upgrade")
    for name in ("ci.yaml", "release.yaml"):
        text = (ROOT / ".github" / "workflows" / name).read_text("utf-8")
        assert "build-args: APT_REFRESH=${{ github.run_id }}" in text, name
