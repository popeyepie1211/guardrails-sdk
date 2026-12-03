import pytest

from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.node import Node


@pytest.fixture
def component_assessment():
    graph = WDAG()
    for name in ("Data_Stream", "Model", "Vitals_Engine"):
        graph.add_node(Node(name, "Owner"))
    graph.add_edge("Data_Stream", "Model")
    graph.add_edge("Model", "Vitals_Engine")
    graph.get_node("Vitals_Engine").update_status("critical")
    return graph, {
        "model_id": "isolated-component",
        "domain": "healthcare",
        "metrics": {name: {"value": 0.2, "status": "normal"} for name in (
            "psi", "ood_score", "gini", "linf", "shap_importance", "statistical_parity", "privacy_score",
        )},
        "wdag_status": {"nodes": graph.to_dict()},
    }


def test_single_direct_critical_component_requires_human_review(component_assessment):
    _, assessment = component_assessment
    decision = DigitalJudge().judge(assessment)
    assert decision["diagnosis"] == "SYSTEM_INSTABILITY"
    assert decision["recommended_action"] == "HUMAN_GOVERNANCE_REVIEW"
    assert decision["recommendation"]["supporting_actions"] == []
    assert decision["recommendation"]["automation_allowed"] is False
    assert decision["evidence"][0]["signal"] == "wdag_status"
    assert decision["evidence"][0]["status"] == "critical"
    assert "Vitals_Engine" in decision["evidence"][0]["detail"]
    assert "Multiple" not in decision["verdict"]
    report = GovernanceReportBuilder().build(decision, assessment)
    assert [item["name"] for item in report["affected_components"]] == ["Vitals_Engine"]
    assert "unresolved" in report["governance_impact"][0]


def test_direct_critical_fallback_preserves_existing_diagnosis_priority(component_assessment):
    _, assessment = component_assessment
    assessment["metrics"]["gini"]["status"] = "critical"
    assessment["metrics"]["shap_importance"]["status"] = "warning"
    decision = DigitalJudge().judge(assessment)
    assert decision["diagnosis"] == "MODEL_PERFORMANCE_ANOMALY"
    assert [finding["diagnosis"] for finding in decision["findings"]] == [
        "MODEL_PERFORMANCE_ANOMALY", "TRANSPARENCY_DEGRADATION",
    ]


def test_fallback_preserves_independent_risk_until_that_node_recovers(component_assessment):
    graph, assessment = component_assessment
    judge = DigitalJudge()
    upstream = graph.get_node("Data_Stream")
    downstream = graph.get_node("Vitals_Engine")
    upstream.update_status("critical")
    graph.propagate_impact(upstream)
    assessment["wdag_status"]["nodes"] = graph.to_dict()
    assert judge.judge(assessment)["recommended_action"] == "ISOLATE_MODEL"

    for _ in range(2):
        upstream.update_status("normal")
        graph.propagate_impact(upstream)
    assessment["wdag_status"]["nodes"] = graph.to_dict()
    assert upstream.status == "green"
    assert downstream.direct_status == "critical" and downstream.inherited_status == "green"
    assert judge.judge(assessment)["recommended_action"] == "HUMAN_GOVERNANCE_REVIEW"

    downstream.update_status("normal")
    assessment["wdag_status"]["nodes"] = graph.to_dict()
    assert judge.judge(assessment)["recommended_action"] == "HUMAN_GOVERNANCE_REVIEW"
    downstream.update_status("normal")
    graph.propagate_impact(downstream)
    assessment["wdag_status"]["nodes"] = graph.to_dict()
    assert judge.judge(assessment)["recommended_action"] == "NO_ACTION"


@pytest.mark.parametrize("node", [
    {"status": "warning", "direct_status": "warning"},
    {"status": "critical", "direct_status": "green", "inherited_status": "critical"},
    {"status": "green", "direct_status": "green", "status_history": ["critical", "green"]},
])
def test_fallback_requires_current_direct_critical_status(component_assessment, node):
    _, assessment = component_assessment
    assessment["wdag_status"]["nodes"]["Vitals_Engine"] = node
    assert DigitalJudge().judge(assessment)["diagnosis"] == "NORMAL"


@pytest.mark.parametrize(("mode", "diagnosis"), [
    ("missing", "INSUFFICIENT_EVIDENCE"),
    ("timeout", "TELEMETRY_TIMEOUT"),
    ("historical", "NORMAL"),
    ("historical_metrics", "NORMAL"),
])
def test_direct_critical_fallback_preserves_incomplete_timeout_and_historical_paths(component_assessment, mode, diagnosis):
    _, assessment = component_assessment
    if mode == "missing":
        del assessment["metrics"]["psi"]
    elif mode == "timeout":
        assessment["wdag_status"]["nodes"]["Data_Stream"]["heartbeat"] = {"state": "timed_out"}
    elif mode == "historical":
        assessment["evidence_is_current"] = False
    else:
        assessment["metrics"]["evidence_freshness"] = "historical"
    assert DigitalJudge().judge(assessment)["diagnosis"] == diagnosis


def test_systemic_data_drift_healthcare_is_critical():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "FraudDetector-v2",
        "domain": "healthcare",
        "threshold_results": {
            "psi": {"value": 0.42, "status": "critical"},
            "ood_score": {"value": 0.37, "status": "critical"},
        },
        "wdag_status": {
            "nodes": {
                "Data": {"status": "critical"},
                "Model": {"status": "warning"},
            }
        },
    })

    assert result["diagnosis"] == "SYSTEMIC_DATA_DRIFT"
    assert result["severity"] == "CRITICAL"
    assert result["recommended_action"] == "INVESTIGATE_DRIFT"
    assert result["recommendation"]["primary_action"] == "INVESTIGATE_DRIFT"
    assert "REVIEW_DATA_PIPELINE" in result["recommendation"]["supporting_actions"]
    assert "HUMAN_GOVERNANCE_REVIEW" in result["recommendation"]["supporting_actions"]
    assert result["recommendation"]["automation_allowed"] is False
    assert "systemic data drift" in result["verdict"].lower()


def test_adversarial_probe_when_ood_high_but_psi_normal():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "LoanModel-v1",
        "domain": "standard",
        "threshold_results": {
            "psi": {"value": 0.02, "status": "normal"},
            "ood_score": {"value": 0.51, "status": "critical"},
        },
        "wdag_status": {
            "nodes": {
                "Data": {"status": "warning"},
            }
        },
    })

    assert result["diagnosis"] == "ADVERSARIAL_PROBE"
    assert result["severity"] == "HIGH"
    assert result["recommended_action"] == "SECURITY_INVESTIGATION"
    assert "VALIDATE_INPUT_SOURCE" in result["recommendation"]["supporting_actions"]


def test_model_bias_when_fairness_critical_without_population_drift():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "CreditApproval-v3",
        "domain": "finance",
        "threshold_results": {
            "psi": {"value": 0.03, "status": "normal"},
            "statistical_parity": {"value": 0.31, "status": "critical"},
        },
        "wdag_status": {
            "nodes": {
                "Model": {"status": "critical"},
            }
        },
    })

    assert result["diagnosis"] == "MODEL_BIAS"
    assert result["severity"] == "CRITICAL"
    assert result["recommended_action"] == "REVIEW_FAIRNESS"
    assert "RUN_BIAS_AUDIT" in result["recommendation"]["supporting_actions"]
    assert "HUMAN_GOVERNANCE_REVIEW" in result["recommendation"]["supporting_actions"]


def test_sdk_failure_from_dead_nodes():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "RiskModel-v1",
        "domain": "standard",
        "threshold_results": {},
        "wdag_status": {
            "dead_nodes": ["SDK_Intercept"],
        },
    })

    assert result["diagnosis"] == "SDK_FAILURE"
    assert result["severity"] == "CRITICAL"
    assert result["recommended_action"] == "CHECK_INFRASTRUCTURE"
    assert result["recommendation"]["urgency"] == "IMMEDIATE"


def test_system_instability_from_multiple_critical_wdag_nodes():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "DecisionPipeline-v2",
        "domain": "standard",
        "threshold_results": {},
        "wdag_status": {
            "nodes": {
                "Data": {"status": "critical"},
                "Model": {"status": "critical"},
                "Deployment": {"status": "warning"},
            }
        },
    })

    assert result["diagnosis"] == "SYSTEM_INSTABILITY"
    assert result["severity"] == "CRITICAL"
    assert result["recommended_action"] == "ISOLATE_MODEL"
    assert "ROLLBACK_MODEL" in result["recommendation"]["supporting_actions"]


def test_normal_case_recommends_no_action():
    judge = DigitalJudge()

    result = judge.judge({
        "model_id": "StableModel-v1",
        "domain": "standard",
        "threshold_results": {
            "psi": {"value": 0.01, "status": "normal"},
            "ood_score": {"value": 0.01, "status": "normal"},
            "gini": {"value": 0.22, "status": "normal"},
            "linf": {"value": 0.2, "status": "normal"},
            "shap_importance": {"value": 0.8, "status": "normal"},
            "statistical_parity": {"value": 0.02, "status": "normal"},
            "privacy_score": {"value": 0.9, "status": "normal"},
        },
        "wdag_status": {
            "nodes": {
                "Data": {"status": "green"},
                "Model": {"status": "green"},
            }
        },
    })

    assert result["diagnosis"] == "NORMAL"
    assert result["severity"] == "INFO"
    assert result["recommended_action"] == "NO_ACTION"
    assert result["recommendation"]["urgency"] == "NONE"
