import pandas as pd
from typing import Optional


class PrivacyScore:
    """
    Anonymity-based privacy score using uniqueness (k-anonymity proxy).
    """

    @staticmethod
    def compute(df: pd.DataFrame, quasi_columns: list) -> Optional[float]:
        """
        Computes privacy score.

        Score = 1 - (unique_records / total_records)

        Args:
            df (pd.DataFrame)
            quasi_columns (list)

        Returns:
            float
        """

        if not quasi_columns or any(col not in df.columns for col in quasi_columns):
            raise ValueError("Privacy requires existing quasi-identifier columns")
        if len(df) < 2 or df[quasi_columns].isnull().any().any():
            return None

        grouped = df.groupby(quasi_columns).size()

        total = len(df)

        unique_records = (grouped == 1).sum()

        score = 1 - (unique_records / total)

        return float(score)
