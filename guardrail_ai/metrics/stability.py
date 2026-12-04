import numpy as np


class PSI:
    """Population Stability Index with separate out-of-range bins."""

    SEMANTICS = "psi_reference_histogram_tails_v2"

    @staticmethod
    def _proportions(values: np.ndarray, edges: np.ndarray) -> np.ndarray:
        interior, _ = np.histogram(values, bins=edges)
        # NumPy includes the right edge in the final reference bin.
        counts = np.r_[np.count_nonzero(values < edges[0]), interior, np.count_nonzero(values > edges[-1])]
        proportions = counts / values.size
        smoothed = np.where(proportions == 0, 1e-6, proportions)
        return smoothed / smoothed.sum()

    @staticmethod
    def compute_psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
        expected = np.asarray(expected, dtype=float)
        actual = np.asarray(actual, dtype=float)
        if any(values.ndim != 1 or not values.size or not np.isfinite(values).all()
               for values in (expected, actual)):
            raise ValueError("PSI requires nonempty, finite one-dimensional observations")
        if not isinstance(bins, (int, np.integer)) or bins < 1:
            raise ValueError("PSI requires at least one histogram bin")

        low, high = expected.min(), expected.max()
        if low == high:
            # A constant reference has one interior bin containing just that value.
            edges = np.array([low, high])
        else:
            # Interpolate without subtracting opposite-sign extreme values.
            weights = np.linspace(0, 1, bins + 1)
            edges = low * (1 - weights) + high * weights
            edges = np.maximum.accumulate(np.clip(edges, low, high))
        reference = PSI._proportions(expected, edges)
        observed = PSI._proportions(actual, edges)
        return float(np.sum((observed - reference) * np.log(observed / reference)))
