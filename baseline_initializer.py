"""
baseline_initializer.py

Bootstrap baseline statistics for a new model.
Processes a training/historical dataset to compute mean and std for all vitals.
Saves baseline and metadata for later use by the worker.

Usage:
    python baseline_initializer.py \
        --model_id loan_risk_v1 \
        --data data/train.csv \
        --domain finance \
        --prediction_type binary \
        --feature_columns income,credit_score \
        --numerical_features income,credit_score \
        --categorical_features gender \
        --protected_columns gender,race \
        --quasi_identifier_columns gender

Outputs:
    baselines/loan_risk_v1.json           (baseline summary)
    baselines/loan_risk_v1_metadata.json  (model metadata)
"""

import json
import os
import argparse
from contextlib import contextmanager
from guardrail_ai.core.database import connect_database
import logging
import pandas as pd
import numpy as np
from typing import Dict, Any, Optional

# Core Engine Imports
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.metrics.fairness import StatisticalParity, GiniCoefficient
from guardrail_ai.metrics.privacy import PrivacyScore
from guardrail_ai.metrics.stability import PSI
from guardrail_ai.metrics.transparency import SHAPExplainability
from guardrail_ai.metrics.security import Security

# ============================================
# LOGGING
# ============================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)


# ============================================
# BASELINE COMPUTATION
# ============================================
def compute_baseline(
    df: pd.DataFrame,
    metadata: Dict[str, Any],
    window_size: int = 100,
) -> Dict[str, Any]:
    """Measure historical windows using the same raw metrics and SHAP as runtime.

    Unavailable summaries keep mean/std keys, set to None, with a reason. No
    stored deployment baseline is updated by this function. A local explainer
    cache avoids sharing stale baseline artifacts with the worker's cache.
    """
    from guardrail_ai.core.validator import Validator
    from guardrail_ai.metrics.transparency import compute_shap_for_batch

    if not isinstance(df, pd.DataFrame) or df.empty or window_size <= 0:
        raise ValueError("A nonempty historical frame and positive window size are required")
    feature_cols = metadata["feature_columns"]
    pred_col = metadata["prediction_column"]
    numerical_features = metadata["numerical_features"]
    protected_attrs = metadata.get("protected_attributes")
    quasi_ids = metadata.get("quasi_identifier_columns", [])
    fairness_applicable = metadata["prediction_type"] in {"binary", "probability"} and bool(protected_attrs)
    Validator.validate_batch(
        df, feature_cols, pred_col, protected_attrs if fairness_applicable else None, quasi_ids,
        numerical_features, metadata["categorical_features"], metadata["domain"],
        allow_insufficient_optional_evidence=True,
    )
    if not np.isfinite(df[numerical_features + [pred_col]].to_numpy(dtype=float)).all():
        raise ValueError("Historical numerical features and predictions must be finite")

    histories = {name: [] for name in (
        "gini", "psi", "linf", "ood_score", "privacy_score", "shap_importance",
    )}
    if fairness_applicable:
        histories["statistical_parity"] = []
    reasons = {}
    bundle_cache = {}

    def record(name, value):
        if value is None:
            reasons[name] = "Insufficient measurement evidence in historical windows"
        elif not np.isfinite(value):
            raise ValueError(f"Non-finite historical metric: {name}")
        else:
            histories[name].append(float(value))

    for start in range(0, len(df), window_size):
        window = df.iloc[start:start + window_size].copy()
        if len(window) < 10:  # Preserve the existing minimum historical window.
            continue
        record("gini", GiniCoefficient.compute(window[pred_col].to_numpy()))
        record("privacy_score", PrivacyScore.compute(window, quasi_ids) if quasi_ids else None)
        if fairness_applicable:
            record("statistical_parity", StatisticalParity.compute(window, pred_col, protected_attrs))

        psi_values, linf_values, ood_values = [], [], []
        for column in numerical_features:
            expected = df[column].to_numpy()
            actual = window[column].to_numpy()
            psi_values.append(PSI.compute_psi(expected, actual))
            security = Security.compute(expected, actual)
            linf_values.append(security["linf"])
            ood_values.append(security["ood_score"])
        record("psi", np.mean(psi_values) if psi_values else None)
        record("linf", np.mean(linf_values) if linf_values else None)
        record("ood_score", np.mean(ood_values) if ood_values else None)

        shap_result = compute_shap_for_batch(
            window, metadata, "historical-baseline", bundle_cache=bundle_cache,
        )
        if shap_result["available"]:
            record("shap_importance", shap_result["score"])
        else:
            reasons["shap_importance"] = shap_result["reason"]

    summary = {}
    for name, values in histories.items():
        if values and name not in reasons:
            summary[name] = {"mean": float(np.mean(values)), "std": float(np.std(values))}
        else:
            reason = reasons.get(name, "Insufficient historical samples")
            summary[name] = {"mean": None, "std": None, "status": "unavailable", "reason": reason}
            logger.warning("Historical %s baseline unavailable: %s", name, reason)
    summary["psi"]["semantics"] = PSI.SEMANTICS
    summary["shap_importance"]["semantics"] = SHAPExplainability.SEMANTICS
    if not fairness_applicable:
        summary["statistical_parity"] = {"mean": None, "std": None, "status": "unavailable",
            "availability": "NOT_APPLICABLE", "reason": "SPD requires bounded favourable outcomes and configured protected groups"}
    if not quasi_ids:
        summary["privacy_score"].update(availability="NOT_APPLICABLE", reason="No quasi-identifiers configured")
    return {
        "baseline_summary": summary,
        "distributions": {"numerical": {column: df[column].tolist() for column in numerical_features}},
    }

# ============================================
# METADATA BUILDER
# ============================================
def build_metadata(
    df: pd.DataFrame,
    feature_columns: list,
    prediction_column: str,
    domain: str,
    prediction_type: str,
    numerical_features: list,
    categorical_features: list,
    protected_attributes: Dict[str, Any] = None,
    quasi_identifier_columns: list = None
) -> Dict[str, Any]:
    """
    Build model metadata.
    """
    metadata = {
        "domain": domain,
        "feature_columns": feature_columns,
        "prediction_column": prediction_column,
        "prediction_type": prediction_type,
        "numerical_features": numerical_features,
        "categorical_features": categorical_features,
        "protected_attributes": protected_attributes,
        "quasi_identifier_columns": categorical_features if quasi_identifier_columns is None else quasi_identifier_columns,
    }
    
    logger.info(f"✅ Built metadata for domain={domain}, prediction_type={prediction_type}, features={len(feature_columns)}")
    return metadata

# ============================================
# FILE PERSISTENCE
# ============================================
def save_baseline(
    model_id: str,
    baseline: Dict[str, Any],
    metadata: Dict[str, Any],
    output_dir: str = "baselines"
) -> None:
    """
    Save baseline and metadata to JSON files.
    """
    os.makedirs(output_dir, exist_ok=True)
    
    baseline_path = os.path.join(output_dir, f"{model_id}.json")
    metadata_path = os.path.join(output_dir, f"{model_id}_metadata.json")
    
    with open(baseline_path, 'w') as f:
        json.dump(baseline, f, indent=2)
    logger.info(f"✅ Baseline saved to {baseline_path}")
    
    with open(metadata_path, 'w') as f:
        json.dump(metadata, f, indent=2)
    logger.info(f"✅ Metadata saved to {metadata_path}")


class DuplicateRegistrationError(ValueError):
    """A model ID is already registered or currently being registered."""


@contextmanager
def registration_transaction(model_id, connection=None):
    """Hold only a per-model advisory lock; uniqueness remains the final guard."""
    owned = connection is None
    conn = connect_database() if owned else connection
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (model_id,))
            if not cursor.fetchone()[0]:
                raise DuplicateRegistrationError('Model ID is registered or registration is in progress.')
            cursor.execute("""SELECT EXISTS(SELECT 1 FROM models WHERE model_id=%s)
                OR EXISTS(SELECT 1 FROM model_baselines WHERE model_id=%s)
                OR EXISTS(SELECT 1 FROM model_api_keys WHERE model_id=%s)""", (model_id,)*3)
            if cursor.fetchone()[0]:
                raise DuplicateRegistrationError('Model ID is already registered.')
        yield conn
        if owned:
            conn.commit()
    except Exception:
        if owned:
            conn.rollback()
        raise
    finally:
        if owned:
            conn.close()


def save_baseline_to_db(
    model_id: str, model_name: str, domain: str, version: str,
    baseline: Dict[str, Any], metadata: Dict[str, Any],
    api_key_hash: Optional[str] = None, *, connection=None,
) -> None:
    """Insert registration atomically, never replace an existing model or key."""
    with registration_transaction(model_id, connection) as conn:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO models (model_id,model_name,domain) VALUES (%s,%s,%s)",
                           (model_id,model_name,domain))
            cursor.execute("""INSERT INTO model_baselines(model_id,baseline,metadata,version)
                VALUES (%s,%s,%s,%s)""",
                (model_id,json.dumps(baseline,allow_nan=False),json.dumps(metadata,allow_nan=False),version))
            if api_key_hash is not None:
                cursor.execute("INSERT INTO model_api_keys(model_id,api_key_hash) VALUES (%s,%s)",
                               (model_id,api_key_hash))


# ============================================
# CLI
# ============================================
def main():
    parser = argparse.ArgumentParser(
        description="Bootstrap baseline statistics for a Guardrail AI model"
    )
    
    parser.add_argument(
        "--model_id",
        required=True,
        help="Unique model identifier (e.g., loan_risk_v1)"
    )
    parser.add_argument(
        "--data",
        required=True,
        help="Path to training/historical CSV data"
    )
    parser.add_argument(
        "--domain",
        default="finance",
        choices=["finance", "healthcare", "standard"],
        help="Model domain"
    )
    parser.add_argument(
        "--feature_columns",
        default="income,credit_score",
        help="Comma-separated list of feature column names"
    )
    parser.add_argument(
        "--prediction_column",
        default="prediction",
        help="Name of prediction column"
    )
    parser.add_argument(
        "--numerical_features",
        default="income,credit_score",
        help="Comma-separated list of numerical feature names"
    )
    parser.add_argument(
        "--categorical_features",
        default="gender",
        help="Comma-separated categorical feature names; pass an empty string for none"
    )
    parser.add_argument(
        "--prediction_type",
        default="binary",
        choices=["probability", "binary", "multiclass", "regression"],
        help="Prediction type for this model (must match VitalsEngine's supported types)"
    )
    parser.add_argument(
        "--protected_columns",
        default=None,
        help="Comma-separated list of protected attribute column names for fairness (e.g. 'sex,race'). Omit if fairness tracking is not needed for this model."
    )
    parser.add_argument(
        "--protected_column",
        default=None,
        help="(DEPRECATED — use --protected_columns instead) Name of a single protected attribute column (for fairness)"
    )
    parser.add_argument(
        "--quasi_identifier_columns",
        default=None,
        help="Comma-separated quasi-identifier columns. Defaults to categorical_features when omitted; pass an empty string to disable privacy scoring."
    )
    parser.add_argument(
        "--output_dir",
        default="baselines",
        help="Output directory for baseline files"
    )
    parser.add_argument(
        "--window_size",
        type=int,
        default=100,
        help="Window size for metric computation"
    )
    parser.add_argument(
        "--model_version",
        default="v1",
        help="Semantic model version used by worker SHAP pipeline"
    )
    parser.add_argument(
        "--model_name",
        default=None,
        help="Human friendly model name (defaults to model_id)"
    )
    parser.add_argument(
        "--model_artifact_path",
        default=None,
        help="Path to serialized production model artifact used for SHAP"
    )
    parser.add_argument(
        "--preprocessor_artifact_path",
        default=None,
        help="Optional path to serialized preprocessor/pipeline artifact"
    )
    parser.add_argument(
        "--shap_background_path",
        default=None,
        help="CSV path used as deterministic SHAP background dataset"
    )
    parser.add_argument(
        "--skip_db_upsert",
        action="store_true",
        help="Skip writing baseline/metadata to PostgreSQL"
    )
    
    args = parser.parse_args()
    
    logger.info(f"🚀 Baseline Initializer starting...")
    
    # Load data
    logger.info(f"📂 Loading data from {args.data}")
    try:
        df = pd.read_csv(args.data)
        logger.info(f"✅ Loaded {len(df)} records")
    except Exception as e:
        logger.error(f"❌ Failed to load data: {e}")
        return
    
    # Parse columns
    feature_columns = [c.strip() for c in args.feature_columns.split(",")]
    numerical_features = [c.strip() for c in args.numerical_features.split(",")]
    categorical_features = [c.strip() for c in args.categorical_features.split(",") if c.strip()]
    
    # Parse quasi-identifier columns (fall back to categorical_features inside build_metadata)
    quasi_id_columns = None
    if args.quasi_identifier_columns is not None:
        quasi_id_columns = [c.strip() for c in args.quasi_identifier_columns.split(",") if c.strip()]
    
    # Parse protected columns — support new multi-column flag with deprecated single-column alias
    if args.protected_columns:
        protected_columns = [c.strip() for c in args.protected_columns.split(",")]
    elif args.protected_column:
        logger.warning("--protected_column is deprecated, use --protected_columns instead")
        protected_columns = [args.protected_column.strip()]
    else:
        protected_columns = []
    
    protected_attrs = {
        "type": "categorical",
        "columns": [c for c in protected_columns if c in df.columns]
    } if protected_columns and any(c in df.columns for c in protected_columns) else None
    
    # Build metadata
    metadata = build_metadata(
        df,
        feature_columns=feature_columns,
        prediction_column=args.prediction_column,
        domain=args.domain,
        prediction_type=args.prediction_type,
        numerical_features=numerical_features,
        categorical_features=categorical_features,
        protected_attributes=protected_attrs,
        quasi_identifier_columns=quasi_id_columns
    )
    metadata["model_version"] = args.model_version
    if args.model_artifact_path:
        metadata["model_artifact_path"] = args.model_artifact_path
    if args.preprocessor_artifact_path:
        metadata["preprocessor_artifact_path"] = args.preprocessor_artifact_path
    if args.shap_background_path:
        metadata["shap_background_path"] = args.shap_background_path
    metadata["shap_explainer_type"] = metadata.get("shap_explainer_type", "auto")
    
    # Compute baseline
    baseline = compute_baseline(df, metadata, window_size=args.window_size)
    
    # Save
    save_baseline(args.model_id, baseline, metadata, output_dir=args.output_dir)

    if not args.skip_db_upsert:
        save_baseline_to_db(
            model_id=args.model_id,
            model_name=args.model_name or args.model_id,
            domain=args.domain,
            version=args.model_version,
            baseline=baseline,
            metadata=metadata,
        )
    else:
        logger.warning("⚠️ Skipped DB upsert (--skip_db_upsert enabled)")
    
    logger.info(f"✅ Baseline initialization complete for {args.model_id}")
    logger.info(f"📁 Output directory: {args.output_dir}")

if __name__ == "__main__":
    main()
