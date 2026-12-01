import numpy as np


class SHAPExplainability:
    """Average per-prediction attribution spread; a vector is one prediction."""

    @staticmethod
    def compute(shap_values: np.ndarray) -> float:
        if shap_values is None:
            return 0.0
        values = np.asarray(shap_values, dtype=float)
        if values.ndim not in (1, 2) or not np.isfinite(values).all():
            raise ValueError("Expected finite SHAP values shaped (features,) or (samples, features).")
        if not values.size:
            return 0.0
        rows = np.abs(np.atleast_2d(values))
        if rows.shape[1] == 1:
            return 0.0  # No spread across features is possible.
        peaks = rows.max(axis=1, keepdims=True)
        scaled = np.divide(rows, peaks, out=np.zeros_like(rows), where=peaks > 0)
        totals = scaled.sum(axis=1, keepdims=True)
        p = np.divide(scaled, totals, out=np.zeros_like(rows), where=totals > 0)
        log_p = np.log(p, out=np.zeros_like(p), where=p > 0)
        entropy = -(p * log_p).sum(axis=1) / np.log(rows.shape[1])
        return float(np.clip((scaled.mean(axis=1) * entropy).mean(), 0, 1))
