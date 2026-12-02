from datetime import datetime, timedelta, timezone

import pytest

from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.heartbeat import HeartbeatMonitor
from guardrail_ai.wdag.node import Node


def complete_metrics():
    return {
        name: {"value": 0.5, "status": "normal", "availability": "AVAILABLE"}
        for name in ("psi", "linf", "ood_score", "shap_importance", "statistical_parity", "privacy_score", "gini")
    }


@pytest.mark.parametrize("value", [True, False])
def test_boolean_required_metric_is_an_error(value):
    metrics = complete_metrics()
    metrics["psi"]["value"] = value
    metrics["ood_score"]["status"] = "critical"
    decision = DigitalJudge().judge({"metrics": metrics})
    assert decision["diagnosis"] == "INSUFFICIENT_EVIDENCE"
    assert decision["confidence"] is None
    assert [item["status"] for item in decision["evidence"] if item["signal"] == "psi"] == ["error"]


@pytest.mark.parametrize("source", ["metrics", "threshold_results"])
@pytest.mark.parametrize("status", ["normal", "critical"])
def test_unavailable_shap_overrides_both_stale_aliases(source, status):
    metrics = complete_metrics()
    metrics["shap_importance"]["status"] = status
    metrics["transparency"] = metrics["shap_importance"].copy()
    payload = {"metrics": metrics, "threshold_results": {}}
    payload[source]["shap_status"] = {"available": False}
    decision = DigitalJudge().judge(payload)
    assert decision["diagnosis"] == "INSUFFICIENT_EVIDENCE"
    assert decision["confidence"] is None
    assert GovernanceReportBuilder().build(decision, payload)["governance_health"] == "INCOMPLETE"
    assert [item["status"] for item in decision["evidence"] if item["signal"] == "shap_importance"] == [
        "insufficient_evidence"
    ]


def test_heartbeat_recovery_preserves_underlying_warning():
    clock = datetime(2026, 1, 1, tzinfo=timezone.utc)
    graph = WDAG()
    node = Node("Data", "owner")
    graph.add_node(node)
    node.update_status("warning")
    monitor = HeartbeatMonitor(graph, timeout_minutes=1, clock=lambda: clock)
    monitor.ping(node.name)
    clock += timedelta(minutes=2)
    assert monitor.check_timeouts() == ["Data"]
    assert monitor.check_timeouts() == []
    assert node.status == "grey"
    assert node.direct_status == "warning"
    monitor.ping(node.name)
    assert monitor.check_timeouts() == []
    assert node.status == "warning"
    assert node.status_history == ["warning"]
