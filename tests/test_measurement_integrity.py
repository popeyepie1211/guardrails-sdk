"""Measurement regressions; all artifacts and database writes are isolated."""

from copy import deepcopy
import importlib
import json
import sys

import joblib
import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import LinearRegression

from baseline_initializer import build_metadata, compute_baseline, main as initialize_baseline
from guardrail_ai.core.threshold import ThresholdEvaluator
from guardrail_ai.core.exceptions import GuardrailException
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.digital_judge import GovernanceReportBuilder
from guardrail_ai.metrics.fairness import StatisticalParity
from guardrail_ai.metrics.privacy import PrivacyScore
from guardrail_ai.metrics.security import Security
from guardrail_ai.metrics.stability import PSI
from guardrail_ai.metrics.transparency import SHAPExplainability


@pytest.mark.parametrize('rates, disparity', [([0.5, 0.5], 0), ([0.75, 0.25], 0.5), ([1, 0], 1)])
def test_fairness_health_preserves_unsigned_raw_disparity(tmp_path, monkeypatch, rates, disparity):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    frame = pd.DataFrame({'group': [0, 0, 1, 1], 'prediction': np.repeat(rates, 2)})
    raw = StatisticalParity.compute(frame, 'prediction', {'type': 'categorical', 'columns': ['group']})
    assert raw == pytest.approx(disparity)
    metrics = evaluated_metrics(statistical_parity=raw)
    assert worker._vital_values(metrics)[0] == pytest.approx(1 - disparity)
    assert metrics['statistical_parity']['value'] == raw
    # Group ordering does not turn this implementation into signed SPD.
    frame['group'] = 1 - frame['group']
    assert StatisticalParity.compute(frame, 'prediction', {'type': 'categorical', 'columns': ['group']}) == raw


@pytest.mark.parametrize('groups, protected', [([0, 0], None), ([0, 0], {'type': 'categorical', 'columns': ['group']})])
def test_fairness_without_comparable_groups_is_unavailable(groups, protected):
    frame = pd.DataFrame({'group': groups, 'prediction': [0, 1]})
    assert StatisticalParity.compute(frame, 'prediction', protected) is None


@pytest.mark.parametrize('values, expected, status', [([1, 2, 3, 4], 0, 'critical'), ([1, 1, 2, 2], 1, 'normal'), ([1, 1, 2, 3], 0.5, 'warning')])
def test_privacy_protection_and_lower_threshold_direction(values, expected, status):
    score = PrivacyScore.compute(pd.DataFrame({'q': values}), ['q'])
    assert score == expected
    assert VitalsEngine.METRIC_DIRECTIONS['privacy_score'] == 'lower'
    result = ThresholdEvaluator.evaluate('privacy_score', score, 0.7, 0.1, 'lower', 'healthcare')
    # Existing thresholds use strict inequalities: the critical boundary itself
    # is warning, not critical. Do not retune thresholds for this fixture.
    assert result['status'] == status


@pytest.mark.parametrize('values', [[], [1]])
def test_privacy_insufficient_sample_is_unavailable(values):
    assert PrivacyScore.compute(pd.DataFrame({'q': values}), ['q']) is None


def test_privacy_missing_quasi_identifier_is_not_a_measurement():
    with pytest.raises(ValueError):
        PrivacyScore.compute(pd.DataFrame({'q': [1, 2]}), ['missing'])


def test_missing_privacy_observations_are_not_silently_dropped():
    assert PrivacyScore.compute(pd.DataFrame({'q': [1, None, 1]}), ['q']) is None


def test_lower_direction_keeps_extreme_deviation_detection():
    result = ThresholdEvaluator.evaluate('privacy_score', 0, 1, 0.1, 'lower', 'standard', history=[])
    assert result['status'] == 'critical'


@pytest.mark.parametrize('features', [1, 2, 5, 20])
def test_uniform_shap_is_normalized_over_features(features):
    values = np.ones((10, features))
    assert SHAPExplainability.compute(values) == pytest.approx(1.0)
    assert SHAPExplainability.compute(np.tile(values, (3, 1))) == pytest.approx(1.0)


def test_shap_concentration_has_exact_entropy_interpretation():
    assert SHAPExplainability.compute(np.array([[1, 0], [1, 0]])) == pytest.approx(0)
    expected = -(0.75 * np.log(0.75) + 0.25 * np.log(0.25)) / np.log(2)
    assert SHAPExplainability.compute(np.array([[3, -1], [3, -1]])) == pytest.approx(expected)


@pytest.mark.parametrize('values', [None, np.array([]), np.zeros((10, 5))])
def test_no_shap_evidence_is_unavailable(values):
    assert SHAPExplainability.compute(values) is None


@pytest.mark.parametrize('bad', [np.nan, np.inf, -np.inf])
def test_nonfinite_shap_is_rejected(bad):
    with pytest.raises(ValueError):
        SHAPExplainability.compute(np.array([[1, bad]]))


def test_multioutput_shap_preserves_feature_axis():
    values = np.array([[3., 1.], [3., 1.]])
    expected = SHAPExplainability.compute(values)
    assert SHAPExplainability.compute(np.stack([values, -values], axis=2)) == pytest.approx(expected)
    assert SHAPExplainability.compute([values, -values]) == pytest.approx(expected)


def test_shap_entropy_is_scale_invariant_without_overflow():
    assert SHAPExplainability.compute(np.full((10, 5), 1e300)) == pytest.approx(1)


def evaluated_metrics(**overrides):
    values = dict(statistical_parity=0, psi=0, linf=1, ood_score=0, privacy_score=1, shap_importance=1)
    values.update(overrides)
    return {name: {'value': value, 'status': 'normal'} for name, value in values.items()}


@pytest.mark.parametrize('actual, ood', [([-1, 0, 1], 0), ([0, 0, 10], 1 / 3), ([10, 10, 10], 1)])
def test_security_card_is_the_measured_in_distribution_fraction(tmp_path, monkeypatch, actual, ood):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    raw = Security.compute(np.array([-1, 0, 1]), np.array(actual))
    assert raw['ood_score'] == pytest.approx(ood)
    metrics = evaluated_metrics(ood_score=raw['ood_score'], linf=raw['linf'])
    assert worker._vital_values(metrics)[2] == pytest.approx(1 - ood)
    metrics['privacy_score']['status'] = 'critical'
    metrics['statistical_parity']['status'] = 'critical'
    assert worker._vital_values(metrics)[2] == pytest.approx(1 - ood)


@pytest.mark.parametrize('value', [None, np.nan, np.inf, -0.1, 1.1])
def test_missing_or_invalid_ood_never_becomes_a_security_score(tmp_path, monkeypatch, value):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    with pytest.raises(ValueError):
        worker._vital_values(evaluated_metrics(ood_score=value))


def test_security_deviation_and_missing_reference():
    reference = np.array([-1, 0, 1])
    deviations = [Security.linf_norm(reference, np.array([value])) for value in [0, 2, 10]]
    assert deviations[0] < deviations[1] < deviations[2]
    assert Security.compute(np.array([]), np.array([1])) == {'linf': None, 'ood_score': None}
    assert Security.ood_score(np.ones(3), np.full(3, 10)) == 1


class CapturedDatabase:
    """Database boundary only: real worker, engine, SHAP, WDAG and Judge execute."""

    def __init__(self, baseline, metadata):
        self.baseline, self.metadata = baseline, metadata
        self.writes, self.commits, self.rollbacks = [], 0, 0

    def cursor(self, **kwargs):
        return CapturedCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class CapturedCursor:
    def __init__(self, database):
        self.database = database

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, query, params=None):
        self.query = query
        if query.lstrip().startswith('INSERT'):
            self.database.writes.append((query, params))

    def executemany(self, query, records):
        for record in records:
            self.execute(query, record)

    def fetchone(self):
        if ('SELECT payload_hash FROM processed_batches' in self.query
                or 'SELECT 1 FROM model_vitals' in self.query):
            return None
        if 'pg_try_advisory_lock' in self.query:
            return (True, 'processed_batches')
        return {'baseline': deepcopy(self.database.baseline), 'metadata': deepcopy(self.database.metadata), 'version': 'v1'}

    def fetchall(self):
        return []

    def close(self):
        pass


@pytest.fixture
def monitoring(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    worker.model_bundle_cache.clear()
    worker.shap_validation_cache.clear()
    worker.wdag_runtime_cache.clear()
    x, z = np.meshgrid(np.linspace(-1, 1, 8), np.linspace(-1, 1, 10))
    frame = pd.DataFrame({'x': x.ravel(), 'z': z.ravel(), 'group': np.tile([0, 1], 40)})
    model = LinearRegression().fit(frame[['x', 'z']], 0.5 + 0.1 * frame.x + 0.1 * frame.z)
    frame['prediction'] = model.predict(frame[['x', 'z']])
    artifact = tmp_path / 'model.pkl'
    background = tmp_path / 'background.csv'
    joblib.dump(model, artifact)
    frame[['x', 'z']].to_csv(background, index=False)
    metadata = build_metadata(frame, ['x', 'z'], 'prediction', 'healthcare', 'probability', ['x', 'z'], [], {'type': 'categorical', 'columns': ['group']}, ['group'])
    metadata.update(model_artifact_path=str(artifact), shap_background_path=str(background), shap_explainer_type='linear', model_version='v1')
    baseline = compute_baseline(frame, metadata, window_size=20)
    payload = [{'inputFeatures': row, 'prediction': {'value': prediction}} for row, prediction in zip(frame[['x', 'z', 'group']].to_dict('records'), frame.prediction)]
    batch = {'modelId': 'isolated_measurement_fixture', 'batchId': 'isolated_batch', 'payload': payload}
    return worker, frame, metadata, baseline, batch


def test_genuine_shap_baseline_matches_window_measurements(monitoring):
    worker, frame, metadata, baseline, _ = monitoring
    scores = [SHAPExplainability.compute(worker.compute_shap_for_batch(frame.iloc[start:start + 20], metadata, 'baseline-check')['shap_values']) for start in range(0, len(frame), 20)]
    measured = baseline['baseline_summary']['shap_importance']
    assert measured['mean'] == pytest.approx(np.mean(scores))
    assert measured['std'] == pytest.approx(np.std(scores))
    assert measured['semantics'] == SHAPExplainability.SEMANTICS
    assert measured['mean'] != 0.5
    assert json.loads(json.dumps(baseline))['distributions']['numerical']['x'] == frame.x.tolist()


def test_different_real_attributions_produce_different_baselines(monitoring, tmp_path):
    _, frame, metadata, baseline, _ = monitoring
    model = LinearRegression().fit(frame[['x', 'z']], 0.5 + 0.4 * frame.x)
    path = tmp_path / 'concentrated.pkl'
    joblib.dump(model, path)
    other = compute_baseline(frame, dict(metadata, model_artifact_path=str(path)), window_size=20)
    assert other['baseline_summary']['shap_importance']['mean'] < baseline['baseline_summary']['shap_importance']['mean']


def test_same_model_with_different_history_changes_attribution_baseline(monitoring):
    _, frame, metadata, baseline, _ = monitoring
    changed = frame.copy()
    changed['z'] = 0.0
    changed['prediction'] = joblib.load(metadata['model_artifact_path']).predict(changed[['x', 'z']])
    other = compute_baseline(changed, metadata, window_size=20)
    assert other['baseline_summary']['shap_importance']['mean'] < baseline['baseline_summary']['shap_importance']['mean']


@pytest.mark.parametrize('change', ['background', 'artifact', 'incompatible'])
def test_unavailable_shap_baseline_has_no_numeric_substitute(monitoring, tmp_path, change):
    _, frame, metadata, _, _ = monitoring
    metadata = dict(metadata)
    if change == 'background':
        metadata.pop('shap_background_path')
    elif change == 'artifact':
        metadata['model_artifact_path'] = str(tmp_path / 'missing.pkl')
    else:
        path = tmp_path / 'incompatible.pkl'
        joblib.dump({'not': 'a predictor'}, path)
        metadata['model_artifact_path'] = str(path)
    entry = compute_baseline(frame, metadata)['baseline_summary']['shap_importance']
    assert entry['status'] == 'unavailable'
    assert entry['mean'] is None and entry['std'] is None
    assert entry['reason']
    # Unavailability is explicit and readable by the existing baseline format.
    unavailable = compute_baseline(frame, metadata)
    VitalsEngine(unavailable, metadata)


def test_valid_worker_preserves_raw_evidence_and_persistence_contract(monitoring):
    worker, _, metadata, baseline, batch = monitoring
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    vitals = [record for query, record in database.writes if 'INSERT INTO model_vitals' in query]
    assert len(vitals) == 1 and database.commits == 1
    record = vitals[0]
    metrics = json.loads(record[9])
    assert record[2] == pytest.approx(1 - metrics['statistical_parity']['value'])
    assert record[4] == pytest.approx(1 - metrics['ood_score']['value'])
    assert record[5] == metrics['privacy_score']['value']
    assert record[6] == metrics['shap_importance']['value']
    assert metrics['shap_status']['available'] is True
    assert metrics['measurement_semantics'] == 'vitals_v3'
    assert metrics['psi']['semantics'] == PSI.SEMANTICS
    assert record[11] == len(batch['payload'])
    assert any('INSERT INTO governance_decisions' in query for query, _ in database.writes)
    assert json.loads(record[8])['Data_Stream']['metrics']


def test_baseline_identical_batch_is_normal_and_abnormal_inputs_change_security(monitoring):
    worker, frame, metadata, _, batch = monitoring
    baseline = compute_baseline(frame, metadata, window_size=len(frame))
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    normal = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    assert normal[7] == 'normal'
    assert normal[4] == 1
    model = joblib.load(metadata['model_artifact_path'])
    for event in batch['payload']:
        event['inputFeatures']['x'] = 2.0
        features = pd.DataFrame([event['inputFeatures']])[['x', 'z']]
        event['prediction']['value'] = float(model.predict(features)[0])
    other_database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, other_database) is True
    abnormal = next(record for query, record in other_database.writes if 'INSERT INTO model_vitals' in query)
    assert abnormal[7] == 'critical'
    # All x values are OOD, no z values are OOD: mean per-feature OOD = 1/2.
    assert abnormal[4] == pytest.approx(0.5)
    # A genuinely measured large PSI saturates only the persisted display card.
    assert json.loads(abnormal[9])['psi']['value'] > 1
    assert abnormal[3] == 0
    assert json.loads(abnormal[9])['linf']['value'] > json.loads(normal[9])['linf']['value']


@pytest.mark.parametrize('failure', ['numeric', 'missing_feature', 'nonfinite', 'empty', 'no_reference', 'partial_reference', 'no_shap', 'legacy_shap_baseline', 'legacy_psi_baseline', 'metric_exception', 'unbounded_predictions'])
def test_failed_or_incomplete_batches_never_write_fake_vitals(monitoring, failure):
    worker, _, metadata, baseline, batch = monitoring
    if failure == 'numeric':
        for event in batch['payload']:
            event['inputFeatures']['x'] = 'not-a-number'
    elif failure == 'missing_feature':
        for event in batch['payload']:
            event['inputFeatures'].pop('x')
    elif failure == 'nonfinite':
        batch['payload'][0]['prediction']['value'] = np.inf
    elif failure == 'empty':
        batch['payload'] = []
    elif failure == 'no_reference':
        baseline['distributions']['numerical'] = {}
    elif failure == 'partial_reference':
        baseline['distributions']['numerical'].pop('x')
    elif failure == 'no_shap':
        metadata['model_artifact_path'] = 'missing.pkl'
    elif failure == 'legacy_psi_baseline':
        baseline['baseline_summary']['psi'].pop('semantics')
    elif failure == 'metric_exception':
        metadata['quasi_identifier_columns'] = ['q']
        for event in batch['payload']:
            event['inputFeatures']['q'] = {}
    elif failure == 'unbounded_predictions':
        batch['payload'][0]['prediction']['value'] = 2
    else:
        baseline['baseline_summary']['shap_importance'].pop('semantics', None)
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is False
    assert database.writes == []
    assert database.commits == 0


def test_report_uses_actual_privacy_and_transparency_directions():
    report = GovernanceReportBuilder()
    assert report._threshold_summary('privacy_score', {'mean': 0.7, 'std': 0.1, 'k': 2}).startswith('<')
    text = report._threshold_summary('shap_importance', {'mean': 0.7, 'std': 0.1, 'k': 2})
    assert '<' in text and 'or >' in text


@pytest.mark.parametrize('psi, card', [(0, 1), (0.1, 0.9), (0.5, 0.5), (1, 0), (2, 0)])
def test_stability_display_saturates_without_changing_raw_psi(tmp_path, monkeypatch, psi, card):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    metrics = evaluated_metrics(psi=psi)
    original = deepcopy(metrics)
    assert worker._vital_values(metrics)[1] == pytest.approx(card)
    assert metrics == original
    threshold = ThresholdEvaluator.evaluate('psi', metrics['psi']['value'], 0, 0.1, 'upper', 'standard')
    assert threshold['value'] == psi


def test_large_measured_psi_does_not_produce_negative_card(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    measured = PSI.compute_psi(np.tile([0., 1.], 50), np.full(100, 100.))
    assert measured > 1
    metrics = evaluated_metrics(psi=measured)
    assert worker._vital_values(metrics)[1] == 0
    assert metrics['psi']['value'] == measured


def test_psi_baseline_matches_runtime_reference_windows(monitoring):
    _, frame, metadata, baseline, _ = monitoring
    engine = VitalsEngine(baseline, metadata)
    scores = [engine.compute_batch(frame.iloc[start:start + 20])['metrics']['psi']['value']
              for start in range(0, len(frame), 20)]
    summary = baseline['baseline_summary']['psi']
    assert summary['semantics'] == PSI.SEMANTICS
    assert summary['mean'] == pytest.approx(np.mean(scores))
    assert summary['std'] == pytest.approx(np.std(scores))


@pytest.mark.parametrize('prediction_type', ['probability', 'regression'])
def test_no_group_models_preserve_real_evidence_and_store_null_fairness(monitoring, tmp_path, prediction_type):
    worker, frame, metadata, _, batch = monitoring
    metadata = dict(metadata, prediction_type=prediction_type, protected_attributes=None)
    if prediction_type == 'regression':
        model = LinearRegression().fit(frame[['x', 'z']], 100000 + 50000 * frame.x + 25000 * frame.z)
        path = tmp_path / 'regressor.pkl'
        joblib.dump(model, path)
        metadata['model_artifact_path'] = str(path)
        frame['prediction'] = model.predict(frame[['x', 'z']])
        for event, prediction in zip(batch['payload'], frame.prediction):
            event['prediction']['value'] = float(prediction)
    baseline = compute_baseline(frame, metadata, window_size=20)
    assert baseline['baseline_summary']['shap_importance']['mean'] is not None
    shap = worker.compute_shap_for_batch(frame, metadata, batch['modelId'])
    assert shap['available'] is True
    engine = VitalsEngine(baseline, dict(metadata, shap_values=shap['shap_values']))
    evidence = engine.compute_batch(frame)['metrics']
    assert evidence['statistical_parity']['value'] is None
    assert evidence['statistical_parity']['availability'] == 'NOT_APPLICABLE'
    assert evidence['psi']['value'] == pytest.approx(0)
    assert evidence['ood_score']['value'] == pytest.approx(0)
    assert evidence['privacy_score']['value'] == pytest.approx(1)
    assert evidence['shap_importance']['value'] == pytest.approx(shap['score'])
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    record = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    assert record[2] is None and database.commits == 1
    assert json.loads(record[9])['statistical_parity']['reason']


def test_absent_privacy_configuration_preserves_independent_worker_evidence(monitoring):
    worker, _, metadata, baseline, batch = monitoring
    metadata = dict(metadata, quasi_identifier_columns=[])
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    record = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    assert record[5] is None and database.commits == 1
    assert json.loads(record[9])['privacy_score']['availability'] == 'NOT_APPLICABLE'


def test_offline_baseline_accepts_explicit_empty_optional_columns(monitoring, tmp_path, monkeypatch):
    _, frame, metadata, _, _ = monitoring
    historical = tmp_path / 'historical.csv'
    frame.to_csv(historical, index=False)
    output = tmp_path / 'offline'
    monkeypatch.setattr(sys, 'argv', [
        'baseline_initializer.py', '--model_id', 'offline', '--data', str(historical),
        '--feature_columns', 'x,z', '--numerical_features', 'x,z',
        '--categorical_features', '', '--quasi_identifier_columns', '',
        '--model_artifact_path', metadata['model_artifact_path'],
        '--shap_background_path', metadata['shap_background_path'],
        '--skip_db_upsert', '--output_dir', str(output),
    ])

    initialize_baseline()

    baseline = json.loads((output / 'offline.json').read_text(encoding='utf-8'))
    saved_metadata = json.loads((output / 'offline_metadata.json').read_text(encoding='utf-8'))
    assert saved_metadata['categorical_features'] == []
    assert saved_metadata['quasi_identifier_columns'] == []
    assert baseline['baseline_summary']['privacy_score']['availability'] == 'NOT_APPLICABLE'
    assert baseline['baseline_summary']['shap_importance']['semantics'] == SHAPExplainability.SEMANTICS
