from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from guardrail_ai.core.baseline_initializer import BaselineInitializer
from guardrail_ai.core.threshold import ThresholdEvaluator
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder
from guardrail_ai.metrics.fairness import GiniCoefficient
from guardrail_ai.metrics.privacy import PrivacyScore
from guardrail_ai.metrics.transparency import SHAPExplainability
from guardrail_ai.wdag.executor import WDAGExecutor
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.node import Node


def test_recovery_clears_only_inherited_failures():
    graph = WDAG()
    for name in ("data", "model", "deployment", "other"):
        graph.add_node(Node(name, "owner"))
    graph.add_edge("data", "model")
    graph.add_edge("other", "model")
    graph.add_edge("model", "deployment")
    engine = Mock()
    run = WDAGExecutor(graph, engine)

    def observe(name, status):
        engine.compute_batch.return_value = {"metrics": {}, "overall_status": status}
        run.run(name, None)
        return [graph.get_node(n).status for n in ("data", "model", "deployment")]

    assert observe("data", "critical") == ["critical"] * 3
    assert observe("model", "normal") == ["critical"] * 3
    assert observe("other", "warning") == ["critical"] * 3
    assert observe("data", "normal") == ["critical"] * 3
    assert observe("data", "normal") == ["green", "warning", "warning"]
    assert observe("other", "normal") == ["green"] * 3
    assert observe("model", "critical") == ["green", "critical", "critical"]
    assert observe("data", "normal") == ["green", "critical", "critical"]


def test_privacy_alert_matches_report_and_judge():
    for ids, expected in [([1, 1, 2, 2], "normal"), ([1, 2, 3, 4], "critical")]:
        value = PrivacyScore.compute(pd.DataFrame({"id": ids}), ["id"])
        result = ThresholdEvaluator.evaluate("privacy_score", value, 0.9, 0.05,
                    VitalsEngine.METRIC_DIRECTIONS["privacy_score"], "standard", history=[])
        assert result["status"] == expected
        assert GovernanceReportBuilder()._threshold_summary("privacy_score", result).startswith("< ")
        decision = DigitalJudge().judge({"metrics": {"privacy_score": result}})
        assert decision["diagnosis"] == ("NORMAL" if expected == "normal" else "PRIVACY_RISK")


@pytest.mark.parametrize("row", [[1, -1, 1], [2, 0, 1], [0, 0, 0], [1]])
def test_shap_score_independent_of_batch_size(row):
    score = SHAPExplainability.compute(row)
    assert 0 <= score <= 1
    assert SHAPExplainability.compute([row]) == pytest.approx(score)
    assert SHAPExplainability.compute([row] * 20) == pytest.approx(score)
    if row == [1, -1, 1]:
        assert score == pytest.approx(1)


def test_package_gini_uses_reference_windows_not_raw_predictions():
    preds = np.r_[np.full(100, 80), np.tile([20, 80], 50)]
    df = pd.DataFrame({"x": preds, "p": preds})
    result = BaselineInitializer(df, {"prediction_column": "p", "numerical_features": ["x"]}).compute()
    scores = [GiniCoefficient.compute(window) for window in np.split(preds, 2)]
    assert result["baseline_summary"]["gini"] == pytest.approx(
        {"mean": np.mean(scores), "std": np.std(scores)})
