from datetime import timedelta

import pandas as pd
import pytest

from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.digital_judge import DigitalJudge
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.heartbeat import HeartbeatMonitor
from guardrail_ai.wdag.node import Node


def batch(actual, expected):
    keys = set(VitalsEngine.METRIC_DIRECTIONS) - {"statistical_parity"}
    baseline = {"baseline_summary": {k: {"mean": 0, "std": 1} for k in keys},
                "distributions": {"numerical": {"x": expected}}}
    baseline["baseline_summary"]["ood_score"]["std"] = 0.1
    metadata = dict(domain="healthcare", prediction_type="regression", prediction_column="p",
                    feature_columns=["x"], numerical_features=["x"], categorical_features=[],
                    quasi_identifier_columns=["x"])
    return VitalsEngine(baseline, metadata).compute_batch(pd.DataFrame({"x": actual, "p": 1.0}))


@pytest.mark.parametrize(("actual", "expected"), [
    ([1, float("inf")], [1, 2]), ([1, 2], [float("-inf"), 1]), ([1], [1, 2]),
])
def test_too_few_finite_feature_samples(actual, expected):
    result = batch(actual, expected)
    for key in ("psi", "linf", "ood_score", "shap_importance"):
        assert result["metrics"][key] == {"status": "unavailable", "value": None}
    if len(actual) == 1:
        assert result["overall_status"] == "unavailable"
    assert DigitalJudge().judge(result)["diagnosis"] == "INCONCLUSIVE"


def test_drift_survives_unavailable_sdk_shap():
    result = batch([20, 21, float("inf")], [1, 2, float("nan")])
    assert result["metrics"]["ood_score"]["value"] == 1.0
    assert DigitalJudge().judge(dict(result, domain="healthcare"))["diagnosis"] == "SYSTEMIC_DATA_DRIFT"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), None])
def test_invalid_numeric_evidence_cannot_support_diagnosis(value):
    decision = DigitalJudge().judge({"metrics": {
        "psi": {"value": value, "status": "normal"}, "ood_score": "critical"}})
    assert decision["diagnosis"] == "INCONCLUSIVE"


@pytest.mark.parametrize("domain", ["healthcare", "finance"])
def test_domain_escalates_only_real_findings(domain):
    metrics = {"psi": "normal", "shap_importance": "unavailable"}
    judge = DigitalJudge()
    result = judge.judge({"domain": domain, "metrics": metrics})
    assert (result["severity"], result["recommended_action"]) == ("INFO", "NO_ACTION")
    metrics["privacy_score"] = "critical"
    assert judge.judge({"domain": domain, "metrics": metrics})["severity"] == "CRITICAL"


def test_heartbeat_recovery_preserves_underlying_warning():
    graph = WDAG()
    node = Node("Data", "owner")
    graph.add_node(node)
    node.update_status("warning")
    monitor = HeartbeatMonitor(graph, timeout_minutes=1)
    monitor.ping(node.name)
    monitor.last_seen[node.name] -= timedelta(minutes=2)
    for _ in range(2):
        assert monitor.check_timeouts() == ["Data"]
        assert node.status == "grey"
    monitor.ping(node.name)
    assert monitor.check_timeouts() == []
    assert node.status == "warning"
