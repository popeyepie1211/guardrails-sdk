from typing import Dict, Any
import pandas as pd

from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.failure import SystemFailure
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.wdag.heartbeat import HeartbeatMonitor


class WDAGExecutor:
    """
    Orchestrates validation, metric computation, and WDAG updates.
    """

    def __init__(self, graph: WDAG, engine: VitalsEngine) -> None:
        self.graph = graph
        self.engine = engine
        self.heartbeat = HeartbeatMonitor(graph)

    # -----------------------------
    # Execute a node
    # -----------------------------
    def run(self, node_name: str, df: pd.DataFrame) -> Dict[str, Any]:
        node = self.graph.get_node(node_name)

        try:
            # -----------------------------
            # Compute metrics
            # -----------------------------
            result = self.engine.compute_batch(df)

            metrics = result["metrics"]
            overall_status = result["overall_status"]
            if overall_status not in {"normal", "warning", "critical"} or not metrics:
                raise ValueError("No valid batch evaluation evidence")

            # -----------------------------
            # Update node
            # -----------------------------
            node.update_metrics(metrics)
            status_map = {
            "normal": "green",
            "warning": "warning",
            "critical": "critical"
}
            node.assessment_complete = all(
                isinstance(item, dict) and item.get("availability", "AVAILABLE") == "AVAILABLE"
                and item.get("status") in {"normal", "warning", "critical"}
                for item in metrics.values()
            )
            recovery_evidence = all(
                isinstance(item, dict) and (
                    item.get("availability", "AVAILABLE") == "NOT_APPLICABLE"
                    or item.get("status") in {"normal", "warning", "critical"}
                ) for item in metrics.values()
            )
            # Inapplicable dimensions are not healthy observations, but also
            # cannot prevent recovery of applicable risks forever. Insufficient
            # applicable evidence must not clear a prior direct alert.
            if (recovery_evidence or overall_status == "critical" or node.direct_status == "green"
                    or overall_status == "warning" and node.direct_status != "critical"):
                node.update_status(status_map[overall_status])
            self.heartbeat.ping(node_name)

            # -----------------------------
            # If critical → propagate
            # -----------------------------
            self.graph.propagate_impact(node)
            
            return {
                "node": node_name,
                "status": overall_status,
                "metrics": metrics,
            }

        except Exception as e:
            # -----------------------------
            # System failure handling
            # -----------------------------
            failure = SystemFailure.from_exception(e,
                                                   stage=node_name)

            self.graph.inject_failure(node_name, failure.to_dict())

            return {
                "node": node_name,
                "status": "critical",
                "error": failure.to_dict(),
            }
