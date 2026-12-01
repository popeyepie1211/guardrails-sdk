import pytest

from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder


@pytest.mark.parametrize("metrics", [
    {}, {"ood_score": "critical"}, {"psi": {"status": "no_baseline"}},
    {"shap_importance": "normal", "shap_status": {"available": False}},
])
def test_incomplete_evidence(metrics):
    payload = {"metrics": metrics}
    decision = DigitalJudge().judge(payload)
    assert decision["diagnosis"] == "INCONCLUSIVE"
    assert GovernanceReportBuilder().build(decision, payload)["governance_health"] == "UNKNOWN"


def test_concurrent_findings_preserve_primary_and_evidence():
    decision = DigitalJudge().judge({"metrics": {
        "psi": "critical", "ood_score": "critical", "privacy_score": "warning",
    }})
    assert decision["diagnosis"] == "SYSTEMIC_DATA_DRIFT"
    assert [f["diagnosis"] for f in decision["findings"]] == [
        "SYSTEMIC_DATA_DRIFT", "PRIVACY_RISK",
    ]
    assert decision["findings"][1]["evidence"][0]["signal"] == "privacy_score"
