
from typing import Dict, List
import math
from guardrail_ai.core.exceptions import ThresholdConfigurationError
from guardrail_ai.config import DOMAIN_CONFIG

class ThresholdEvaluator:
    

    DOMAIN_CONFIG = DOMAIN_CONFIG

    @staticmethod
    def evaluate(
        metric_name: str,
        value: float,
        mean: float,
        std: float,
        direction: str,
        domain: str,
        history: List[str] = None,
    ) -> dict:

        if not all(math.isfinite(number) for number in (value, mean, std)) or std < 0:
            raise ThresholdConfigurationError("Threshold inputs must be finite, with nonnegative std")
        if direction not in {"upper", "lower", "two-sided"}:
            raise ThresholdConfigurationError(f"Invalid direction: {direction}")
        if domain not in ThresholdEvaluator.DOMAIN_CONFIG:
            raise ThresholdConfigurationError(f"Unsupported domain: {domain}")

        config = ThresholdEvaluator.DOMAIN_CONFIG[domain]
        k = config["k"]
        persistence_required = config["persistence"]

        # -----------------------------
        # Edge Case: std = 0
        # -----------------------------
                # -----------------------------
        # Edge Case: std = 0
        # -----------------------------
        if std == 0:
            status = "normal"

            if direction == "upper" and value > mean:
                status = "critical"
            elif direction == "lower" and value < mean:
                status = "critical"
            elif direction == "two-sided" and value != mean:
                status = "critical"

            return {
                "metric": metric_name,
                "value": value,
                "mean": mean,
                "std": std,
                "status": status,
                "domain": domain,
                "k": k,
                "warning": "zero_std_baseline",
            }
        # -----------------------------
        # Thresholds
        # -----------------------------
        warning_upper = mean + (k - 1) * std
        critical_upper = mean + k * std

        warning_lower = mean - (k - 1) * std
        critical_lower = mean - k * std

        status = "normal"

        # -----------------------------
        # Directional Logic
        # -----------------------------
        if direction == "upper":
            if value > critical_upper:
                status = "critical"
            elif value > warning_upper:
                status = "warning"

        elif direction == "lower":
            if value < critical_lower:
                status = "critical"
            elif value < warning_lower:
                status = "warning"

        elif direction == "two-sided":
            if value > critical_upper or value < critical_lower:
                status = "critical"
            elif value > warning_upper or value < warning_lower:
                status = "warning"

        else:
            raise ThresholdConfigurationError(f"Invalid direction: {direction}")

        # -----------------------------
        # Persistence Filter
        # -----------------------------
        if history is not None and persistence_required > 0:
           failures = sum(
            1 for h in history[-persistence_required:] if h in ["warning", "critical"]
                     )

           if status in ["warning", "critical"]:
                extreme = (
                    direction in {"upper", "two-sided"} and value > mean + k * 3 * std
                    or direction in {"lower", "two-sided"} and value < mean - k * 3 * std
                )
                if extreme:
                    status = "critical"

                elif failures < persistence_required:
                   status = "warning"

                else:
                   status = "critical"
        return {
            "metric": metric_name,
            "value": value,
            "mean": mean,
            "std": std,
            "status": status,
            "domain": domain,
            "k": k,
        }
