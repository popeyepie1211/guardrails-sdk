"""Normalized feature-attribution spread and the shared artifact SHAP runtime."""

import logging
import os
import pickle
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)
model_bundle_cache: Dict[str, Dict[str, Any]] = {}


class SHAPExplainability:
    """Shannon entropy of mean absolute attribution across features.

    This measures attribution spread, not explanation quality. Inputs are a
    feature vector, (samples, features), or (samples, features, outputs).
    Legacy lists of output matrices are also supported. Zero evidence is None;
    a nonzero single-feature attribution has spread 1 by convention.
    """

    SEMANTICS = "feature_attribution_entropy_v1"

    @staticmethod
    def compute(shap_values: np.ndarray) -> Optional[float]:
        if shap_values is None:
            return None
        if (isinstance(shap_values, list) and shap_values
                and isinstance(shap_values[0], np.ndarray)
                and shap_values[0].ndim == 2):
            values = np.stack(shap_values, axis=2)
        else:
            values = np.asarray(shap_values, dtype=float)
        if values.size == 0:
            return None
        if values.ndim not in (1, 2, 3) or not np.isfinite(values).all():
            raise ValueError("SHAP values must be finite feature attributions")
        magnitude = np.max(np.abs(values))
        if magnitude == 0:
            return None
        # Scale before averaging to avoid overflow; entropy is scale invariant.
        absolute = np.abs(values) / magnitude
        axes = (0, 2) if values.ndim == 3 else 0
        mass = absolute if values.ndim == 1 else np.mean(absolute, axis=axes)
        if mass.size == 1:
            return 1.0
        probabilities = mass / np.sum(mass)
        nonzero = probabilities[probabilities > 0]
        entropy = -np.sum(nonzero * np.log(nonzero))
        score = float(entropy / np.log(mass.size))
        if not -1e-12 <= score <= 1 + 1e-12:
            raise ValueError("Normalized SHAP attribution entropy is out of range")
        # Only round floating-point boundary noise after the proper normalization.
        return min(1.0, max(0.0, score))


def _artifact_cache_key(model_id: str, metadata: Dict[str, Any]) -> str:
    version = str(metadata.get("model_version", "latest"))
    return f"{model_id}:{version}"


def _load_artifact(path: str) -> Any:
    if not path:
        raise ValueError("Artifact path is empty")
    if not os.path.exists(path):
        raise FileNotFoundError(f"Artifact not found at {path}")

    # Try joblib first, then fallback to pickle for generic serialized objects.
    try:
        import joblib
        return joblib.load(path)
    except Exception:
        with open(path, "rb") as f:
            return pickle.load(f)


def _prepare_feature_frame(df: pd.DataFrame, metadata: Dict[str, Any]) -> pd.DataFrame:
    feature_order = metadata.get("feature_order") or metadata.get("feature_columns") or []
    if not feature_order:
        raise ValueError("metadata.feature_columns or metadata.feature_order is required for SHAP")

    missing = [col for col in feature_order if col not in df.columns]
    if missing:
        raise ValueError(f"Missing SHAP feature columns: {missing}")

    return df[feature_order].copy()


def _load_background_frame(feature_cols: List[str], metadata: Dict[str, Any]) -> pd.DataFrame:
    bg_path = metadata.get("shap_background_path")
    bg_rows = int(metadata.get("shap_background_rows", 200))

    if bg_path:
        if not os.path.exists(bg_path):
            raise FileNotFoundError(f"shap_background_path not found: {bg_path}")
        bg_df = pd.read_csv(bg_path)
        missing = [col for col in feature_cols if col not in bg_df.columns]
        if missing:
            raise ValueError(f"Background data missing required columns: {missing}")
        return bg_df[feature_cols].head(bg_rows)

    # Fall back to static samples in metadata if provided.
    samples = metadata.get("shap_background_samples")
    if isinstance(samples, list) and samples:
        bg_df = pd.DataFrame(samples)
        missing = [col for col in feature_cols if col not in bg_df.columns]
        if missing:
            raise ValueError(f"shap_background_samples missing required columns: {missing}")
        return bg_df[feature_cols].head(bg_rows)

    raise ValueError("SHAP requires shap_background_path or shap_background_samples in metadata")


def _build_prediction_function(
    model: Any,
    preprocessor: Optional[Any],
    feature_cols: List[str],
    expect_2d_output: bool = False,
) -> Callable[[np.ndarray], np.ndarray]:
    def _predict_internal(raw_array: np.ndarray) -> np.ndarray:
        frame = pd.DataFrame(raw_array, columns=feature_cols)
        transformed = preprocessor.transform(frame) if preprocessor is not None else frame.values

        if hasattr(model, "predict_proba"):
            proba = model.predict_proba(transformed)
            if getattr(proba, "ndim", 1) == 2 and proba.shape[1] > 1:
                out = proba[:, 1]
            else:
                out = np.ravel(proba)
        elif hasattr(model, "decision_function"):
            out = model.decision_function(transformed)
        else:
            out = model.predict(transformed)

        out = np.asarray(out)
        if expect_2d_output and out.ndim == 1:
            return out.reshape(-1, 1)
        return out

    return _predict_internal


def _encode_raw_categories(background, observations, predict_fn, categorical_columns):
    """Mask one coordinate per raw feature and decode before fitted inference."""
    combined = pd.concat([background, observations], ignore_index=True)
    lookups = {}
    for column in categorical_columns:
        values = combined[column].to_numpy(dtype=object)
        codes, categories = pd.factorize(values)
        # Keep None distinct for pipelines explicitly fitted to impute it.
        codes += 2
        codes[np.fromiter((value is None for value in values), dtype=bool)] = 0
        lookups[column] = np.r_[np.array([None, np.nan], dtype=object), categories]
        combined[column] = codes

    columns = combined.columns

    def predict_encoded(encoded):
        frame = pd.DataFrame(encoded, columns=columns)
        for column, values in lookups.items():
            frame[column] = values[frame[column].to_numpy(dtype=int)]
        return predict_fn(frame)

    matrix = combined.to_numpy(dtype=float)
    return matrix[:len(background)], matrix[len(background):], predict_encoded


def _raw_feature_masker(background):
    from shap.maskers import Independent

    class RawFeatureMasker(Independent):
        def invariants(self, sample):
            # Nearby numeric inputs can take different paths in the fitted model.
            return (self.data == sample) | (np.isnan(self.data) & np.isnan(sample))

    return RawFeatureMasker(background)


def _get_model_bundle(model_id: str, metadata: Dict[str, Any], feature_cols: List[str], *, bundle_cache=None) -> Dict[str, Any]:
    import shap
    from sklearn.pipeline import Pipeline as SklearnPipeline

    cache = model_bundle_cache if bundle_cache is None else bundle_cache
    cache_key = _artifact_cache_key(model_id, metadata)
    if cache_key in cache:
        return cache[cache_key]

    model_path = metadata.get("model_artifact_path")
    if not model_path:
        raise ValueError("metadata.model_artifact_path is required for production SHAP")

    preprocessor_path = metadata.get("preprocessor_artifact_path")
    explainer_type = str(metadata.get("shap_explainer_type", "auto")).lower()

    model = _load_artifact(model_path)
    preprocessor = _load_artifact(preprocessor_path) if preprocessor_path else None


    # Auto-detect sklearn Pipeline and split into preprocessor + estimator
    if isinstance(model, SklearnPipeline):
        if preprocessor_path:
            logger.warning(
                f"[WARN] model_artifact_path for {model_id} is a sklearn Pipeline, "
                f"but preprocessor_artifact_path is also set. "
                f"Preferring the explicit preprocessor_artifact_path; "
                f"using the last Pipeline step as the estimator."
            )
            # Use the last step as the estimator, keep the explicitly-loaded preprocessor
            model = model.steps[-1][1]
        else:
            # Auto-split: all steps except last become the preprocessor,
            # last step becomes the estimator. Both retain their fitted state
            # because we're referencing the same already-fitted step objects.
            if len(model.steps) > 1:
                preprocessor = SklearnPipeline(model.steps[:-1])
            # else: single-step pipeline, no preprocessor needed
            model = model.steps[-1][1]
            logger.info(
                f"[OK] Detected combined sklearn Pipeline at model_artifact_path for {model_id}; "
                f"auto-splitting into preprocessor ({len(preprocessor.steps) if preprocessor else 0} steps) "
                f"+ estimator ({type(model).__name__}) for SHAP"
            )


    background_df = _load_background_frame(feature_cols, metadata)
    background_array = background_df.values
    predict_fn = _build_prediction_function(model, preprocessor, feature_cols)
    if explainer_type in {"tree", "linear"}:
        transformed_background = preprocessor.transform(background_df) if preprocessor is not None else background_array
        if explainer_type == "tree":
            explainer = shap.TreeExplainer(model, data=transformed_background)
        else:
            explainer = shap.LinearExplainer(model, transformed_background)
    elif len(background_df.select_dtypes(exclude="number").columns):
        # Build the mixed-input explainer per batch to handle unseen categories.
        explainer = None
    elif explainer_type == "kernel":
        explainer = shap.KernelExplainer(predict_fn, background_array)
    else:
        explainer = shap.Explainer(predict_fn, background_array)

    bundle = {
        "cache_key": cache_key,
        "model": model,
        "preprocessor": preprocessor,
        "predict_fn": predict_fn,
        "background_frame": background_df,
        "explainer": explainer,
        "feature_cols": feature_cols,
        "model_version": str(metadata.get("model_version", "latest")),
        "explainer_type": explainer_type,
    }
    cache[cache_key] = bundle
    logger.info(f"[OK] Loaded model artifact and SHAP explainer for {cache_key}")
    return bundle

def compute_shap_for_batch(
    df: pd.DataFrame,
    metadata: Dict[str, Any],
    model_id: str,
    *,
    bundle_cache=None,
) -> Dict[str, Any]:
    """
    Compute SHAP values using the real production model artifact.
    Returns batch scalar score, per-feature summary, and raw values for engine usage.
    """
    feature_cols = metadata.get("feature_order") or metadata.get("feature_columns") or []
    if not feature_cols:
        return {
            "available": False,
            "reason": "missing_feature_columns",
            "shap_values": None,
            "score": None,
            "feature_importance": {},
            "top_features": [],
            "model_version": str(metadata.get("model_version", "unknown")),
            "explainer_type": str(metadata.get("shap_explainer_type", "unknown")),
        }

    try:
        X_df = _prepare_feature_frame(df, metadata)
        bundle = _get_model_bundle(model_id, metadata, feature_cols, bundle_cache=bundle_cache)
        explainer = bundle["explainer"]
        explainer_type = bundle["explainer_type"]

        if explainer_type in {"tree", "linear"}:
            X_eval = bundle["preprocessor"].transform(X_df) if bundle.get("preprocessor") is not None else X_df.values
            raw_shap = explainer.shap_values(X_eval)
        else:
            background = bundle["background_frame"]
            categorical = background.select_dtypes(exclude="number").columns.union(
                X_df.select_dtypes(exclude="number").columns, sort=False
            )
            samples = X_df.to_numpy()
            if len(categorical):
                import shap

                encoded_background, samples, predict = _encode_raw_categories(
                    background, X_df, bundle["predict_fn"], categorical
                )
                if explainer_type == "kernel":
                    explainer = shap.KernelExplainer(predict, encoded_background)
                else:
                    explainer = shap.Explainer(predict, _raw_feature_masker(encoded_background))
            if explainer_type == "kernel":
                raw_shap = explainer.shap_values(samples)
            else:
                raw_shap = explainer(samples).values

        if isinstance(raw_shap, list):
            shap_values = np.mean([np.abs(np.asarray(v)) for v in raw_shap], axis=0)
        else:
            shap_values = np.abs(np.asarray(raw_shap))

        # Handle multiclass outputs: shap may return a 3D array (n_samples, n_features, n_classes)
        # Reduce across the class axis by taking the mean absolute contribution per feature.
        if shap_values.ndim == 3:
            shap_values = np.mean(shap_values, axis=2)

        if shap_values.ndim == 1:
            shap_values = shap_values.reshape(-1, 1) if len(feature_cols) == 1 else shap_values.reshape(1, -1)
        if shap_values.ndim != 2 or shap_values.shape[1] != len(feature_cols):
            raise ValueError("SHAP feature count does not match the original feature columns")
        score = SHAPExplainability.compute(shap_values)
        if score is None:
            raise ValueError("SHAP attribution spread is unavailable: no nonzero attributions")

        magnitude = np.max(shap_values)
        mean_abs = np.mean(shap_values / magnitude, axis=0) * magnitude
        importance_map = {
            feature_cols[i]: float(mean_abs[i])
            for i in range(len(feature_cols))
        }
        top_features = [
            {"name": name, "weight": weight}
            for name, weight in sorted(importance_map.items(), key=lambda item: item[1], reverse=True)[:5]
        ]

        logger.info(
            f"[OK] Computed SHAP from real model for {model_id} "
            f"(version={bundle['model_version']}, features={len(importance_map)})"
        )

        return {
            "available": True,
            "reason": "ok",
            "shap_values": shap_values,
            "score": score,
            "feature_importance": importance_map,
            "top_features": top_features,
            "model_version": bundle["model_version"],
            "explainer_type": bundle["explainer_type"],
        }

    except Exception as e:
        logger.error(f"[ERROR] SHAP computation unavailable for {model_id}: {e}")
        return {
            "available": False,
            "reason": str(e),
            "shap_values": None,
            "score": None,
            "feature_importance": {},
            "top_features": [],
            "model_version": str(metadata.get("model_version", "unknown")),
            "explainer_type": str(metadata.get("shap_explainer_type", "unknown")),
        }
