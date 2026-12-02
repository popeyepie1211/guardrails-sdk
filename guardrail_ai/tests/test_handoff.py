import numpy as np
import pandas as pd
import pytest

from guardrail_ai.config import METRIC_DIRECTIONS
from guardrail_ai.core.baseline_initializer import BaselineInitializer
from guardrail_ai.core.threshold import ThresholdEvaluator
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.digital_judge import GovernanceReportBuilder
from guardrail_ai.metrics.fairness import GiniCoefficient
from guardrail_ai.metrics.privacy import PrivacyScore


def legacy_gini(predictions):
    df = pd.DataFrame({"x": predictions, "p": predictions})
    baseline = BaselineInitializer(df, {"prediction_column": "p", "numerical_features": ["x"]}).compute()
    return baseline["baseline_summary"]["gini"]


def test_package_gini_uses_reference_windows_not_raw_predictions():
    preds = np.r_[np.full(100, 80), np.tile([20, 80], 50)]
    scores = [GiniCoefficient.compute(window) for window in np.split(preds, 2)]
    assert legacy_gini(preds) == pytest.approx({"mean": np.mean(scores), "std": np.std(scores)})


def test_package_gini_counts_only_usable_trailing_windows():
    head = np.full(100, 80)
    tail = np.tile([20, 80], 5)
    scores = [GiniCoefficient.compute(head), GiniCoefficient.compute(tail)]
    assert legacy_gini(np.r_[head, tail]) == pytest.approx({"mean": np.mean(scores), "std": np.std(scores)})
    assert legacy_gini(np.r_[head, tail[:-1]]) == pytest.approx({"mean": scores[0], "std": 0.0})


@pytest.mark.parametrize("predictions", [np.arange(9), np.r_[np.arange(9), np.inf]])
def test_package_gini_marks_unusable_evidence(predictions):
    result = legacy_gini(predictions)
    assert result["mean"] is None and result["std"] is None
    assert result["status"] == "unavailable"
    assert result["reason"]


def test_privacy_and_shap_thresholds_match_report_directions():
    report = GovernanceReportBuilder()
    assert VitalsEngine.METRIC_DIRECTIONS is METRIC_DIRECTIONS
    for ids, expected in [([1, 1, 2, 2], "normal"), ([1, 2, 3, 4], "critical")]:
        value = PrivacyScore.compute(pd.DataFrame({"id": ids}), ["id"])
        result = ThresholdEvaluator.evaluate(
            "privacy_score", value, 0.9, 0.05, METRIC_DIRECTIONS["privacy_score"], "standard", history=[]
        )
        assert result["status"] == expected
        assert report._threshold_summary("privacy_score", result).startswith("< ")
    for score in (0.1, 0.9):
        result = ThresholdEvaluator.evaluate(
            "shap_importance", score, 0.5, 0.04, METRIC_DIRECTIONS["shap_importance"], "standard", history=[]
        )
        assert result["status"] == "critical"
        summary = report._threshold_summary("shap_importance", result)
        assert " or > " in summary
        assert report._threshold_summary("transparency", result) == summary
