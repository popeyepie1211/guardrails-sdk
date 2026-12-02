"""Optional-vital contract: real measurements and worker, captured external I/O."""
from copy import deepcopy
import json
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.encoders import jsonable_encoder

from baseline_initializer import compute_baseline
from guardrail_ai.core.exceptions import MetricComputationError
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder
from tests.test_measurement_integrity import monitoring, CapturedDatabase


@pytest.mark.parametrize('missing', ['groups', 'privacy', 'both', 'single_group', 'partial_privacy', 'null_groups', 'absent_privacy_key'])
def test_optional_absence_persists_null_with_reason_and_other_evidence(monitoring, missing):
    worker, _, metadata, baseline, batch = monitoring
    metadata = deepcopy(metadata)
    if missing in {'groups', 'both'}:
        metadata['protected_attributes'] = None
    if missing in {'privacy', 'both'}:
        metadata['quasi_identifier_columns'] = []
    if missing == 'absent_privacy_key':
        metadata.pop('quasi_identifier_columns')
    if missing == 'single_group':
        for event in batch['payload']:
            event['inputFeatures']['group'] = 0
    if missing == 'null_groups':
        for event in batch['payload']:
            event['inputFeatures']['group'] = None
    if missing == 'partial_privacy':
        metadata['quasi_identifier_columns'] = ['q']
        for event in batch['payload']:
            event['inputFeatures']['q'] = 1
        batch['payload'][0]['inputFeatures']['q'] = None
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    record = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    metrics = json.loads(record[9])
    assert all(np.isfinite(record[index]) for index in (3, 4, 6))
    assert metrics['evaluation_complete'] is False
    name, index = ('statistical_parity', 2) if missing in {'groups', 'both', 'single_group', 'null_groups'} else ('privacy_score', 5)
    assert record[index] is None
    entry = metrics[name]
    assert entry['value'] is None and entry['reason']
    expected = 'INSUFFICIENT_EVIDENCE' if missing in {'single_group', 'partial_privacy', 'null_groups'} else 'NOT_APPLICABLE'
    assert entry['availability'] == expected
    assert entry['status'] != 'normal'
    if missing == 'both':
        assert record[5] is None


def test_no_privacy_baseline_is_explicit_not_a_default(monitoring):
    _, frame, metadata, _, _ = monitoring
    baseline = compute_baseline(frame, dict(metadata, quasi_identifier_columns=[], prediction_type='regression'))
    for name in ('statistical_parity', 'privacy_score'):
        entry = baseline['baseline_summary'][name]
        assert entry['mean'] is None and entry['std'] is None
        assert entry['availability'] == 'NOT_APPLICABLE'
    assert baseline['baseline_summary']['shap_importance']['mean'] is not None


@pytest.mark.parametrize('name,index', [('statistical_parity', 2), ('privacy_score', 5)])
def test_missing_optional_baseline_preserves_raw_measurement_and_null_card(monitoring, name, index):
    worker, _, metadata, baseline, batch = monitoring
    baseline['baseline_summary'].pop(name)
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    record = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    entry = json.loads(record[9])[name]
    assert record[index] is None
    assert isinstance(entry['value'], float)
    assert entry['availability'] == 'INSUFFICIENT_EVIDENCE'
    assert entry['status'] == 'no_baseline' and entry['reason']


@pytest.mark.parametrize('groups', [True, False])
def test_real_classifier_with_and_without_groups_keeps_genuine_vitals(monitoring, tmp_path, groups):
    import joblib
    from sklearn.linear_model import LogisticRegression
    worker, frame, metadata, _, batch = monitoring
    model = LogisticRegression().fit(frame[['x', 'z']], (frame.x + frame.z > 0).astype(int))
    path = tmp_path / 'real_classifier.pkl'
    joblib.dump(model, path)
    metadata = dict(metadata, model_artifact_path=str(path), prediction_type='probability',
                    protected_attributes=metadata['protected_attributes'] if groups else None)
    frame['prediction'] = model.predict_proba(frame[['x', 'z']])[:, 1]
    for event, prediction in zip(batch['payload'], frame.prediction):
        event['prediction']['value'] = float(prediction)
    baseline = compute_baseline(frame, metadata, window_size=20)
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(batch, None, database) is True
    record = next(record for query, record in database.writes if 'INSERT INTO model_vitals' in query)
    assert (record[2] is None) == (not groups)
    assert all(np.isfinite(record[index]) for index in (3, 4, 5, 6))
    metrics = json.loads(record[9])
    assert metrics['statistical_parity']['availability'] == ('AVAILABLE' if groups else 'NOT_APPLICABLE')


def test_metric_error_is_error_not_optional_absence(monitoring):
    worker, frame, metadata, baseline, _ = monitoring
    frame = frame.copy()
    frame['q'] = [{} for _ in range(len(frame))]
    engine = VitalsEngine(baseline, dict(metadata, quasi_identifier_columns=['q']))
    with pytest.raises(MetricComputationError) as error:
        engine.compute_batch(frame)
    assert error.value.availability == 'ERROR'


@pytest.mark.parametrize('value', [None, 0.0, 0.5, 1.0])
def test_api_latest_history_registry_and_stats_preserve_values_and_availability(monkeypatch, value):
    import dbapi
    availability = {'statistical_parity': {'value': value, 'availability': 'NOT_APPLICABLE' if value is None else 'AVAILABLE', 'reason': 'No protected groups' if value is None else None}}
    row = {'model_id': 'isolated_api_fixture', 'fairness': value, 'privacy': None, 'security': 1.0,
           'metrics': json.dumps(availability), 'wdag_trace': '{}'}
    connection = MagicMock()
    cursor = connection.cursor.return_value
    cursor.fetchone.return_value = row
    cursor.fetchall.return_value = [row]
    monkeypatch.setattr(dbapi, 'get_db_connection', lambda: connection)
    responses = [dbapi.get_latest_vitals(model_id=row['model_id']),
                 dbapi.get_vitals_history(model_id=row['model_id'], limit=10, hours=24)[0],
                 dbapi.list_models()[0]]
    for response in responses:
        encoded = json.loads(json.dumps(jsonable_encoder(response), allow_nan=False))
        assert encoded['fairness'] == value and encoded['privacy'] is None
        assert encoded['security'] == 1
        assert encoded['metrics'] == availability
    queries = [call.args[0] for call in cursor.execute.call_args_list]
    assert all('metrics' in query for query in queries)
    cursor.fetchone.return_value = {'avg_fairness': value, 'avg_privacy': None, 'fairness_measurements': 0 if value is None else 1, 'privacy_measurements': 0}
    statistics = dbapi.get_statistics(model_id=row['model_id'], hours=24)
    assert statistics['avg_fairness'] == value and statistics['avg_privacy'] is None
    assert statistics['privacy_measurements'] == 0
    assert 'COUNT(fairness)' in cursor.execute.call_args.args[0]


@pytest.mark.parametrize('critical', [False, True])
def test_governance_does_not_call_optional_absence_healthy_or_hide_critical_evidence(critical):
    metrics = {
        'statistical_parity': {'value': None, 'status': 'not_applicable', 'availability': 'NOT_APPLICABLE', 'reason': 'Regression SPD is not applicable'},
        'privacy_score': {'value': None, 'status': 'insufficient_evidence', 'availability': 'INSUFFICIENT_EVIDENCE', 'reason': 'Insufficient quasi-identifier observations'},
        'psi': {'value': 2 if critical else 0, 'status': 'critical' if critical else 'normal', 'availability': 'AVAILABLE'},
        'ood_score': {'value': 1 if critical else 0, 'status': 'critical' if critical else 'normal', 'availability': 'AVAILABLE'},
    }
    source = {'model_id': 'isolated_governance_fixture', 'metrics': metrics}
    decision = DigitalJudge().judge(source)
    report = GovernanceReportBuilder().build(decision, source)
    if critical:
        assert decision['diagnosis'] == 'SYSTEMIC_DATA_DRIFT'
        assert decision['severity'] == 'HIGH'
        assert report['governance_health'] == 'UNHEALTHY'
    else:
        assert decision['diagnosis'] == 'INSUFFICIENT_EVIDENCE'
        assert decision['confidence'] is None
        assert report['governance_health'] == 'INCOMPLETE'
        assert decision['recommended_action'] == 'HUMAN_GOVERNANCE_REVIEW'
    assert any(item['status'] == 'not_applicable' for item in decision['evidence'])
    assert next(item for item in report['metric_evidence'] if item['metric'] == 'statistical_parity')['value'] is None


def test_completely_unavailable_evidence_is_not_healthy_and_worker_rejects_it(monitoring):
    worker, _, _, _, _ = monitoring
    metrics = {name: {'value': None, 'status': 'insufficient_evidence', 'availability': 'INSUFFICIENT_EVIDENCE', 'reason': 'No observations'}
               for name in ['statistical_parity', 'psi', 'linf', 'ood_score', 'privacy_score', 'shap_importance']}
    with pytest.raises(ValueError, match='Required measurement'):
        worker._vital_values(metrics)
    decision = DigitalJudge().judge({'metrics': metrics})
    assert decision['diagnosis'] == 'INSUFFICIENT_EVIDENCE'


def test_single_genuine_critical_signal_stays_visible_with_missing_optional_vitals():
    source = {'metrics': {
        'privacy_score': {'value': None, 'availability': 'NOT_APPLICABLE', 'status': 'not_applicable', 'reason': 'No quasi-identifiers'},
        'psi': {'value': 2, 'availability': 'AVAILABLE', 'status': 'critical'},
        'ood_score': {'value': 0, 'availability': 'AVAILABLE', 'status': 'normal'},
    }}
    decision = DigitalJudge().judge(source)
    report = GovernanceReportBuilder().build(decision, source)
    assert decision['severity'] == 'HIGH'
    assert report['governance_health'] == 'UNHEALTHY'
    assert any(item['signal'] == 'psi' and item['status'] == 'critical' for item in decision['evidence'])
