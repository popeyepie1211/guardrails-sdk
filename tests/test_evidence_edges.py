import json

import pytest

from guardrail_ai.digital_judge import DigitalJudge


@pytest.mark.parametrize(("domain", "severity"), [("standard", "HIGH"), ("healthcare", "CRITICAL")])
def test_concurrent_findings_preserve_primary_and_evidence(domain, severity):
    result = DigitalJudge().judge({
        "domain": domain,
        "metrics": {"psi": "critical", "ood_score": "critical", "privacy_score": "warning"},
    })
    decision = json.loads(json.dumps(result, allow_nan=False))
    assert decision["diagnosis"] == "SYSTEMIC_DATA_DRIFT"
    assert decision["severity"] == severity
    assert decision["recommended_action"] == "INVESTIGATE_DRIFT"
    primary, secondary = decision["findings"]
    assert primary["diagnosis"] == decision["diagnosis"]
    assert primary["evidence"] == decision["evidence"]
    assert secondary["diagnosis"] == "PRIVACY_RISK"
    assert [item["signal"] for item in secondary["evidence"]] == ["privacy_score"]


def test_historical_findings_have_no_current_support():
    decision = DigitalJudge().judge({
        "evidence_is_current": False,
        "metrics": {"psi": "critical", "ood_score": "critical", "privacy_score": "warning"},
    })
    assert decision["confidence"] is None
    assert len(decision["findings"]) == 2
    assert all(finding["confidence"] is None for finding in decision["findings"])
