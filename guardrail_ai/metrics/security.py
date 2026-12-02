import numpy as np
from typing import Optional


class Security:
    """
    Input-deviation indicators, not an adversarial robustness guarantee.
    L-infinity is a dimensionless maximum standardized reference deviation.
    OOD is the fraction outside reference mean +/- 3 standard deviations.
    """

    @staticmethod
    def linf_norm(expected: np.ndarray, actual: np.ndarray) -> Optional[float]:
    

        if len(expected) == 0 or len(actual) == 0:
           return None

        expected = np.asarray(expected)
        actual = np.asarray(actual)
        if not np.isfinite(expected).all() or not np.isfinite(actual).all():
            raise ValueError("Security measurements require finite inputs")

        mean = np.mean(expected)
        std = np.std(expected) + 1e-6

        return float(np.max(np.abs(actual - mean)) / std)

    @staticmethod
    def ood_score(expected: np.ndarray, actual: np.ndarray, threshold: float = 3.0) -> Optional[float]:
        """
        OOD score: percentage of points outside mean ± k*std
        """
        if len(expected) == 0 or len(actual) == 0:
            return None

        expected = np.asarray(expected)
        actual = np.asarray(actual)
        if not np.isfinite(expected).all() or not np.isfinite(actual).all():
            raise ValueError("Security measurements require finite inputs")

        mean = np.mean(expected)
        std = np.std(expected)

        if std == 0:
            return float(np.mean(actual != mean))

        lower = mean - threshold * std
        upper = mean + threshold * std

        ood_count = np.sum((actual < lower) | (actual > upper))

        return float(ood_count / len(actual))

    @staticmethod
    def compute(expected: np.ndarray, actual: np.ndarray) -> dict:
        """
        Combined security metric
        """
        return {
            "linf": Security.linf_norm(expected, actual),
            "ood_score": Security.ood_score(expected, actual)
        }
