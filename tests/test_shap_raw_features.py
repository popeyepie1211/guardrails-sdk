import joblib
import numpy as np
import pandas as pd
import pytest
import shap
from sklearn.compose import ColumnTransformer
from sklearn.linear_model import LinearRegression, LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder

from baseline_initializer import build_metadata, compute_baseline
from guardrail_ai.metrics.transparency import (
    _encode_raw_categories,
    _get_model_bundle,
    _raw_feature_masker,
    compute_shap_for_batch,
)


@pytest.mark.parametrize('classification', [True, False])
def test_mixed_pipeline_explains_the_original_prediction(tmp_path, classification):
    frame = pd.DataFrame({'amount': np.linspace(1, 20, 20), 'kind': ['a', 'b'] * 10})
    if not classification:
        frame['amount'] += 1_000_000
    features = list(frame)
    preprocess = ColumnTransformer([
        ('amount', 'passthrough', ['amount']),
        ('kind', OneHotEncoder(handle_unknown='ignore', sparse_output=False), ['kind']),
    ])
    target = frame.amount - frame.amount.iloc[0] + 8 * (frame.kind == 'b')
    estimator = LogisticRegression() if classification else LinearRegression()
    labels = target.gt(12).astype(int) if classification else target
    model = make_pipeline(preprocess, estimator).fit(frame, labels)
    predict = (lambda values: model.predict_proba(values)[:, 1]) if classification else model.predict
    background = frame.iloc[:10].copy()
    path = tmp_path / 'pipeline.joblib'
    joblib.dump(model, path)
    metadata = build_metadata(
        frame, features, 'prediction', 'standard', 'binary' if classification else 'regression',
        ['amount'], ['kind'], quasi_identifier_columns=[],
    )
    metadata.update(model_artifact_path=str(path), shap_background_samples=background.to_dict('records'))
    frame.loc[19, 'kind'] = 'unseen'
    frame['prediction'] = model.predict(frame[features])
    baseline = compute_baseline(frame, metadata, window_size=10)

    cache = {}
    scores = []
    for start in (0, 10):
        window = frame.iloc[start:start + 10]
        measured = compute_shap_for_batch(window, metadata, 'mixed', bundle_cache=cache)
        assert measured['available']
        assert list(measured['feature_importance']) == features
        assert measured['shap_values'].shape == (len(window), len(features))
        assert np.isfinite(measured['shap_values']).all()
        bundle = _get_model_bundle('mixed', metadata, features, bundle_cache=cache)
        bg, encoded, decoded_predict = _encode_raw_categories(background, window[features], bundle['predict_fn'], ['kind'])
        expected = predict(window[features])
        np.testing.assert_allclose(decoded_predict(encoded), expected)
        explanation = shap.Explainer(decoded_predict, _raw_feature_masker(bg))(encoded)
        np.testing.assert_allclose(explanation.base_values + explanation.values.sum(axis=1), expected)
        np.testing.assert_allclose(measured['shap_values'], np.abs(explanation.values))
        scores.append(measured['score'])
    summary = baseline['baseline_summary']['shap_importance']
    assert summary['mean'] == pytest.approx(np.mean(scores))
    assert summary['std'] == pytest.approx(np.std(scores))


def test_numeric_only_pipeline_reuses_its_model_agnostic_explainer(tmp_path):
    frame = pd.DataFrame({'a': range(12), 'b': np.square(range(12))})
    model = LinearRegression().fit(frame, 3 * frame.a + frame.b)
    model_path = tmp_path / 'numeric.joblib'
    joblib.dump(model, model_path)
    metadata = dict(feature_columns=list(frame), model_artifact_path=str(model_path),
                    shap_background_samples=frame.to_dict('records'))
    cache = {}
    before = _get_model_bundle('numeric', metadata, list(frame), bundle_cache=cache)
    output = compute_shap_for_batch(frame, metadata, 'numeric', bundle_cache=cache)
    assert output['available']
    assert np.isfinite(output['shap_values']).all()
    assert list(output['feature_importance']) == list(frame)
    assert before['explainer'] is not None
    assert _get_model_bundle('numeric', metadata, list(frame), bundle_cache=cache)['explainer'] is before['explainer']
