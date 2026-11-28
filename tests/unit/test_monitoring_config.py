"""The alert rules may only use metrics the API really exports, and compose must wire them up."""

from __future__ import annotations

import re
from pathlib import Path

from wattmagent.api.metrics import ApiMetrics

ROOT = Path(__file__).resolve().parents[2]
MON = ROOT / "deploy" / "monitoring"


def exported_names() -> set[str]:
    """Metric names from the live /metrics text, plus the _bucket/_sum/_count of histograms."""
    text = ApiMetrics("test").render()
    names = set(re.findall(r"^# TYPE (\S+) (?:counter|gauge|histogram)", text, flags=re.M))
    for histogram in re.findall(r"^# TYPE (\S+) histogram", text, flags=re.M):
        names |= {f"{histogram}_bucket", f"{histogram}_sum", f"{histogram}_count"}
    return names


def test_every_metric_in_the_alert_rules_is_exported() -> None:
    used = set(re.findall(r"\bwattmagent_[a-z_]+", (MON / "alerts.yml").read_text("utf-8")))
    assert used, "no metrics found in alerts.yml"
    assert used <= exported_names(), used - exported_names()


def test_the_alert_tests_only_use_exported_metrics() -> None:
    used = set(re.findall(r"\bwattmagent_[a-z_]+", (MON / "alerts_test.yml").read_text("utf-8")))
    assert used <= exported_names(), used - exported_names()


def test_every_alert_has_a_severity_and_a_summary_and_a_wait() -> None:
    text = (MON / "alerts.yml").read_text("utf-8")
    alerts = re.split(r"^\s*- alert: ", text, flags=re.M)[1:]
    assert len(alerts) >= 6
    for block in alerts:
        name = block.splitlines()[0]
        assert re.search(r"severity: (warning|critical)", block), name
        assert "summary:" in block, name
        assert re.search(r"^\s+for: \d+m", block, flags=re.M), name  # no flapping on one sample


def test_every_alert_has_a_unit_test() -> None:
    rules = set(re.findall(r"- alert: (\w+)", (MON / "alerts.yml").read_text("utf-8")))
    tested = set(re.findall(r"alertname: (\w+)", (MON / "alerts_test.yml").read_text("utf-8")))
    assert tested == rules, (
        rules ^ tested
    )  # a rule without a test (or a test without a rule) is a gap


def test_prometheus_scrapes_the_api_service_and_loads_the_rules() -> None:
    prom = (MON / "prometheus.yml").read_text("utf-8")
    compose = (ROOT / "deploy" / "compose.yaml").read_text("utf-8")
    assert "alerts.yml" in prom and "/metrics" in prom
    assert "api:8000" in prom and re.search(r"^  api:", compose, flags=re.M)
    assert "profiles: [monitoring]" in compose  # off unless asked for
    assert '"127.0.0.1:9090:9090"' in compose  # the UI is not exposed to the internet
    assert "prometheus:v2.55.1" in compose and "prometheus:v2.55.1" in (
        ROOT / ".github" / "workflows" / "ci.yaml"
    ).read_text("utf-8")


def test_prometheus_hands_alerts_to_the_alertmanager_service() -> None:
    import yaml

    prom = yaml.safe_load((MON / "prometheus.yml").read_text("utf-8"))
    targets = [
        t
        for am in prom["alerting"]["alertmanagers"]
        for sc in am["static_configs"]
        for t in sc["targets"]
    ]
    assert targets == ["alertmanager:9093"]
    compose = yaml.safe_load((ROOT / "deploy" / "compose.yaml").read_text("utf-8"))
    am = compose["services"]["alertmanager"]
    assert am["profiles"] == ["monitoring"] and am["ports"] == ["127.0.0.1:9093:9093"]  # not public
    assert "alertmanager" in compose["services"]["prometheus"]["depends_on"]
    assert "alertmanager_data" in compose["volumes"]


def alert_names() -> set[str]:
    return set(re.findall(r"- alert: (\w+)", (MON / "alerts.yml").read_text("utf-8")))


def test_both_alertmanager_configs_route_every_alert_and_inhibit_on_api_down() -> None:
    import yaml

    for name in ("alertmanager.yml", "alertmanager.webhook.yml"):
        cfg = yaml.safe_load((MON / name).read_text("utf-8"))
        receivers = {r["name"] for r in cfg["receivers"]}
        assert cfg["route"]["receiver"] in receivers, name
        assert all(r["receiver"] in receivers for r in cfg["route"]["routes"]), name
        assert cfg["route"]["repeat_interval"], name  # an unresolved alert is repeated, not once
        rule = cfg["inhibit_rules"][0]
        assert rule["source_matchers"] == ['alertname="ApiDown"'], name


def test_the_default_alertmanager_is_honest_that_it_delivers_nothing() -> None:
    import yaml

    text = (MON / "alertmanager.yml").read_text("utf-8")
    cfg = yaml.safe_load(text)
    assert [r["name"] for r in cfg["receivers"]] == ["nobody"]
    assert "SENDS NOTHING" in text and "webhook_configs" not in text


def test_the_webhook_url_is_read_from_a_file_never_written_in_the_config() -> None:
    import yaml

    text = (MON / "alertmanager.webhook.yml").read_text("utf-8")
    hooks = yaml.safe_load(text)["receivers"][0]["webhook_configs"]
    assert hooks[0]["url_file"].startswith("/etc/alertmanager/secrets/") and "url" not in hooks[0]
    assert not re.search(
        r"https?://[^\s]*webhook/[A-Za-z0-9]", text.replace("<your-webhook-id>", "")
    )
    ignore = (ROOT / ".gitignore").read_text("utf-8")
    assert (
        "deploy/monitoring/secrets/*" in ignore
    )  # the secret file cannot be committed by accident
    assert (MON / "secrets" / ".gitkeep").exists()  # the folder the compose file mounts exists


def test_ci_checks_the_alertmanager_config_with_amtool() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yaml").read_text("utf-8")
    assert "prom/alertmanager:v0.27.0" in ci and "check-config alertmanager.yml" in ci
    assert "prom/alertmanager:v0.27.0" in (ROOT / "deploy" / "compose.yaml").read_text("utf-8")
