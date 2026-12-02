from typing import Dict, Any, Optional
import pandas as pd
import numpy as np

class StatisticalParity:
    """
    Maximum absolute difference of group mean predictions (unsigned SPD).
    For favourable-outcome probabilities/labels in [0, 1], disparity is in
    [0, 1] and higher is worse. Missing comparative evidence returns None.
    Supports:
    - single categorical protected attribute
    - multiple categorical protected attributes
    - one-hot protected attributes
    """

    @staticmethod
    def compute(
        df: pd.DataFrame,
        prediction_column: str,
        protected_attributes: Optional[Dict[str, Any]],
    ) -> Optional[float]:
        if not protected_attributes or df.empty:
            return None
        if not np.isfinite(df[prediction_column].to_numpy(dtype=float)).all():
            raise ValueError("Statistical parity requires finite predictions")
        attr_type = protected_attributes["type"]
        columns = protected_attributes["columns"]
        if not columns or df[columns].isnull().any().any():
            return None

        group_rates = {}

        if attr_type == "categorical":
            for col in columns:
                rates = (
                    df.groupby(col)[prediction_column]
                    .mean()
                    .to_dict()
                )
                if len(rates) < 2:
                    return None

                for group_name, rate in rates.items():
                    group_rates[f"{col}={group_name}"] = rate

        elif attr_type == "one_hot":
            for col in columns:
                mask = df[col] == 1
                if mask.sum() == 0:
                    continue

                group_rates[col] = df.loc[mask, prediction_column].mean()

        else:
            raise ValueError("Invalid protected attribute type.")

        if len(group_rates) < 2:
            return None

        rates = list(group_rates.values())
        if not np.isfinite(rates).all():
            raise ValueError("Statistical parity requires finite group means")
        max_diff = 0.0

        for i in range(len(rates)):
            for j in range(i + 1, len(rates)):
                diff = abs(rates[i] - rates[j])
                max_diff = max(max_diff, diff)

        return float(max_diff)
    


class GiniCoefficient:
    """
    Computes Gini Coefficient for prediction inequality.
    """

    @staticmethod
    def compute(predictions: np.ndarray) -> float:
        """
        Compute Gini coefficient.

        Handles:
        - binary predictions
        - probability predictions
        - multiclass probabilities (converted to max confidence)

        Args:
            predictions (np.ndarray): model predictions

        Returns:
            float: gini coefficient
        """

        if len(predictions) == 0:
            return 0.0

        predictions = np.asarray(predictions)

        # -----------------------------
        # Handle multiclass probabilities
        # -----------------------------
        if predictions.ndim == 2:
            predictions = np.max(predictions, axis=1)

        # Flatten
        predictions = predictions.flatten()

        # All zeros
        if np.all(predictions == 0):
            return 0.0

        mean = np.mean(predictions)

        if mean == 0:
            return 0.0

        n = len(predictions)

        # Efficient pairwise difference computation
        diff_sum = np.abs(
            predictions[:, None] - predictions[None, :]
        ).sum()

        gini = diff_sum / (2 * n * n * mean)

        return float(gini)
