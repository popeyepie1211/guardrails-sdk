"""Deterministic governance lifecycle regressions; only external I/O is captured."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from guardrail_ai.core.threshold import ThresholdEvaluator
from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.heartbeat import HeartbeatMonitor
from guardrail_ai.wdag.node import Node
from tests.test_measurement_integrity import monitoring, CapturedDatabase, CapturedCursor
from tests.test_vital_engine import baseline_with_fairness, metadata_with_fairness
from tests.test_optional_vitals_schema import isolated_dsn


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def now(self):
        return self.value

    def advance(self, **duration):
        self.value += timedelta(**duration)


def graph_with(*names):
    graph = WDAG()
    for name in names:
        graph.add_node(Node(name, 'fixture'))
    return graph


@pytest.fixture
def worker_module(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = importlib.import_module('worker_auditor')
    worker.wdag_runtime_cache.clear()
    return worker


def threshold_step(worker, model_id, value, baseline=None, metadata=None):
    engine, _, _ = worker.build_engine_and_graph(model_id, baseline or baseline_with_fairness(), metadata or metadata_with_fairness())
    result = ThresholdEvaluator.evaluate('psi', value, 0.05, 0.01, 'upper', 'standard', engine.persistence.get_history('psi'))
    engine.persistence.save_metric_status('psi', result['status'])
    return result['status']


def test_threshold_history_survives_engine_reconstruction_and_models_are_isolated(worker_module):
    worker = worker_module
    assert threshold_step(worker, 'a', 0.05) == 'normal'
    assert [threshold_step(worker, 'a', 0.085) for _ in range(4)] == ['warning', 'warning', 'warning', 'critical']
    assert threshold_step(worker, 'b', 0.085) == 'warning'
    assert [threshold_step(worker, 'a', 0.05) for _ in range(3)] == ['normal'] * 3
    assert threshold_step(worker, 'a', 0.085) == 'warning'
    assert worker.wdag_runtime_cache['b']['persistence'].get_history('psi') == ['warning']


def test_configuration_changes_reset_history_but_batch_shap_does_not(worker_module):
    worker = worker_module
    threshold_step(worker, 'a', 0.085)
    metadata = dict(metadata_with_fairness(), shap_values=np.ones((4, 2)))
    threshold_step(worker, 'a', 0.085, metadata=metadata)
    assert len(worker.wdag_runtime_cache['a']['persistence'].get_history('psi')) == 2
    metadata['model_version'] = 'v2'
    assert threshold_step(worker, 'a', 0.085, metadata=metadata) == 'warning'
    assert worker.wdag_runtime_cache['a']['persistence'].get_history('psi') == ['warning']
    baseline = baseline_with_fairness()
    baseline['baseline_summary']['psi']['mean'] = 0.06
    threshold_step(worker, 'a', 0.085, baseline=baseline, metadata=metadata)
    assert worker.wdag_runtime_cache['a']['persistence'].get_history('psi') == ['warning']


@pytest.mark.parametrize('status', ['warning', 'critical'])
def test_graph_propagation_and_recovery_preserve_direct_evidence(status):
    graph = graph_with('a', 'b', 'c')
    graph.add_edge('a', 'b'); graph.add_edge('b', 'c')
    graph.nodes['a'].update_status(status)
    graph.propagate_impact(graph.nodes['a'])
    assert [item.status for item in graph.nodes.values()] == [status] * 3
    assert graph.nodes['b'].direct_status == 'green'
    graph.nodes['a'].update_status('green')
    graph.propagate_impact(graph.nodes['a'])
    expected = 'critical' if status == 'critical' else 'green'
    assert [item.status for item in graph.nodes.values()] == [expected] * 3
    graph.nodes['a'].update_status('green')
    graph.propagate_impact(graph.nodes['a'])
    assert [item.status for item in graph.nodes.values()] == ['green'] * 3
    graph.nodes['b'].update_status('critical')
    graph.propagate_impact(graph.nodes['a'])
    assert graph.nodes['b'].status == graph.nodes['c'].status == 'critical'
    assert graph.nodes['a'].status == 'green'


def test_multiple_upstreams_and_existing_weight_gate_are_order_independent():
    graph = graph_with('a', 'b', 'weak', 'child')
    graph.add_edge('a', 'child', weight=0.5)
    graph.add_edge('b', 'child', weight=1)
    graph.add_edge('weak', 'child', weight=0.49)
    graph.nodes['weak'].update_status('critical')
    graph.propagate_impact(graph.nodes['weak'])
    assert graph.nodes['child'].status == 'green'
    graph.nodes['a'].update_status('critical')
    graph.nodes['b'].update_status('warning')
    graph.propagate_impact(graph.nodes['b'])
    assert graph.nodes['child'].status == 'critical'
    for _ in range(2):
        graph.nodes['a'].update_status('green')
    graph.propagate_impact(graph.nodes['a'])
    assert graph.nodes['child'].status == 'warning'
    graph.nodes['b'].update_status('green')
    graph.propagate_impact(graph.nodes['b'])
    assert graph.nodes['child'].status == 'green'
    graph.nodes['a'].update_status('critical')
    graph.propagate_impact(graph.nodes['a'])
    assert graph.nodes['child'].status == 'critical'


@pytest.mark.parametrize('source,target', [('a', 'a'), ('c', 'a')])
def test_cycle_rejection_leaves_graph_and_weights_unchanged(source, target):
    graph = graph_with('a', 'b', 'c')
    graph.add_edge('a', 'b'); graph.add_edge('b', 'c')
    previous, weights = deepcopy(graph.to_dict()), dict(graph.weights)
    with pytest.raises(ValueError, match='cycle'):
        graph.add_edge(source, target)
    assert graph.to_dict() == previous and graph.weights == weights
    graph.nodes['a'].update_status('warning'); graph.propagate_impact(graph.nodes['a'])
    assert graph.nodes['c'].status == 'warning'


def test_heartbeat_boundaries_never_observed_timeout_and_recovery():
    clock, graph = Clock(), graph_with('observed', 'never')
    monitor = HeartbeatMonitor(graph, timeout_minutes=10, clock=clock.now)
    assert monitor.check_timeouts() == []
    assert graph.nodes['never'].heartbeat['state'] == 'never_observed'
    monitor.ping('observed')
    clock.advance(minutes=10)
    assert monitor.check_timeouts() == []
    clock.advance(microseconds=1)
    assert monitor.check_timeouts() == ['observed']
    assert monitor.check_timeouts() == []
    assert graph.nodes['observed'].status == 'grey'
    assert graph.nodes['never'].heartbeat['state'] == 'never_observed'
    monitor.ping('observed')
    assert graph.nodes['observed'].status == 'green'
    assert graph.nodes['observed'].heartbeat['transition'] == 'recovered'


@pytest.mark.parametrize('source', [{}, {'wdag_status': {'nodes': {'a': {'status': 'grey'}}}},
                                  {'wdag_status': {'inactive_nodes': ['a']}},
                                  {'wdag_status': {'nodes': {'a': {'status': 'green', 'heartbeat': {'state': 'never_observed'}}}}}])
def test_empty_grey_and_never_observed_evidence_are_not_healthy(source):
    decision = DigitalJudge().judge(source)
    report = GovernanceReportBuilder().build(decision, source)
    assert decision['diagnosis'] == 'INSUFFICIENT_EVIDENCE'
    assert decision['confidence'] is None and report['governance_health'] == 'INCOMPLETE'


def test_missing_psi_is_not_normal_counter_evidence_for_an_adversarial_diagnosis():
    decision = DigitalJudge().judge({'metrics': {'ood_score': {'value': 1, 'status': 'critical'}}})
    assert decision['diagnosis'] == 'INSUFFICIENT_EVIDENCE'
    assert decision['severity'] == 'HIGH'
    assert any(item['signal'] == 'ood_score' and item['status'] == 'critical' for item in decision['evidence'])


def test_failed_metric_evidence_is_not_a_healthy_or_confident_assessment():
    decision = DigitalJudge().judge({'metrics': {'gini': {'value': float('nan'), 'status': 'normal'}}})
    assert decision['diagnosis'] == 'INSUFFICIENT_EVIDENCE'
    assert decision['confidence'] is None
    assert any(item['signal'] == 'gini' and item['status'] == 'error' for item in decision['evidence'])


def test_timeout_is_not_confirmed_sdk_failure_and_does_not_hide_drift():
    source = {'wdag_status': {'heartbeat_status': 'timeout'}}
    decision = DigitalJudge().judge(source)
    assert decision['diagnosis'] == 'TELEMETRY_TIMEOUT'
    assert decision['severity'] == 'LOW' and decision['confidence'] is None
    assert 'does not prove' in decision['verdict']
    assert DigitalJudge().judge({'wdag_status': {'heartbeat': 'timeout'}})['diagnosis'] == 'TELEMETRY_TIMEOUT'
    source['metrics'] = {'psi': {'value': 2, 'status': 'critical'}, 'ood_score': {'value': 1, 'status': 'critical'}}
    decision = DigitalJudge().judge(source)
    assert decision['diagnosis'] == 'SYSTEMIC_DATA_DRIFT'
    assert decision['severity'] == 'HIGH'
    assert any(item['signal'] == 'heartbeat' for item in decision['evidence'])
    assert decision['confidence_semantics'] == 'rule_derived_support_not_calibrated_probability'


def latest_vitals(database):
    return next(record for query, record in reversed(database.writes) if 'INSERT INTO model_vitals' in query)


def test_genuine_worker_warning_critical_recovery_optional_gap_and_failed_batch(monitoring):
    worker, _, metadata, baseline, full = monitoring
    clock = Clock()
    worker.build_engine_and_graph(full['modelId'], baseline, metadata)[2].heartbeat.clock = clock.now
    database = CapturedDatabase(baseline, metadata)
    normal = deepcopy(full); normal['payload'] = normal['payload'][20:40]
    warning = deepcopy(full); warning['payload'] = warning['payload'][:20]
    observed = []
    for batch, expected in [(normal, 'normal'), (warning, 'warning'), (full, 'critical'), (normal, 'normal')]:
        assert worker.process_batch(batch, None, database) is True
        record = latest_vitals(database)
        assert record[7] == expected
        trace, metrics = json.loads(record[8]), json.loads(record[9])
        observed.append((record[7], trace['Data_Stream']['status']))
        assert len({node['status'] for node in trace.values()}) == 1
        clock.advance(seconds=1)
    assert observed == [('normal','green'), ('warning','warning'), ('critical','critical'), ('normal','critical')]
    runtime = worker.wdag_runtime_cache[full['modelId']]
    history = deepcopy(runtime['persistence'].metric_history)
    node_history = list(runtime['graph'].nodes['Data_Stream'].status_history)
    bad = deepcopy(full); bad['payload'][0]['inputFeatures']['x'] = 'invalid'
    writes = len(database.writes)
    assert worker.process_batch(bad, None, database) is False
    runtime = worker.wdag_runtime_cache[full['modelId']]
    assert runtime['persistence'].metric_history == history and len(database.writes) == writes
    gap = deepcopy(normal)
    for event in gap['payload']:
        event['inputFeatures']['group'] = 0
    assert worker.process_batch(gap, None, database) is True
    runtime = worker.wdag_runtime_cache[full['modelId']]
    assert runtime['persistence'].get_history('statistical_parity') == list(history['statistical_parity'])
    assert runtime['graph'].nodes['Data_Stream'].status_history == node_history
    assert latest_vitals(database)[2] is None
    assert worker.process_batch(normal, None, database) is True
    assert {node['status'] for node in json.loads(latest_vitals(database)[8]).values()} == {'green'}


def test_idle_polling_records_one_timeout_without_fake_vitals_and_recovers(monitoring):
    worker, _, metadata, baseline, full = monitoring
    clock = Clock()
    worker.build_engine_and_graph(full['modelId'], baseline, metadata)[2].heartbeat.clock = clock.now
    normal = deepcopy(full); normal['payload'] = normal['payload'][20:40]
    database = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(normal, None, database)
    count = sum('INSERT INTO model_vitals' in query for query, _ in database.writes)
    history = deepcopy(worker.wdag_runtime_cache[full['modelId']]['persistence'].metric_history)
    clock.advance(minutes=11)
    assert worker.check_idle_heartbeats(database) == [full['modelId']]
    assert worker.check_idle_heartbeats(database) == []
    assert sum('INSERT INTO model_vitals' in query for query, _ in database.writes) == count
    assert worker.wdag_runtime_cache[full['modelId']]['persistence'].metric_history == history
    decision = next(record for query, record in reversed(database.writes) if 'INSERT INTO governance_decisions' in query)
    assert decision[5] == 'TELEMETRY_TIMEOUT' and decision[7] is None
    assert worker.process_batch(normal, None, database)
    trace = json.loads(latest_vitals(database)[8])
    assert trace['Data_Stream']['heartbeat']['transition'] == 'recovered'
    assert trace['Data_Stream']['status'] == 'green'


def test_database_commit_failure_does_not_advance_runtime(monitoring):
    worker, _, metadata, baseline, full = monitoring
    good = CapturedDatabase(baseline, metadata)
    assert worker.process_batch(full, None, good)
    previous = worker.runtime_checkpoint(worker.wdag_runtime_cache[full['modelId']])
    class FailedCommit(CapturedDatabase):
        def commit(self):
            raise RuntimeError('isolated commit failure')
    failed = FailedCommit(baseline, metadata)
    assert worker.process_batch(full, None, failed) is False
    assert worker.runtime_checkpoint(worker.wdag_runtime_cache[full['modelId']]) == previous
    assert failed.commits == 0 and failed.rollbacks == 1


def test_regression_inapplicable_fairness_does_not_block_applicable_risk_recovery(monitoring):
    from baseline_initializer import compute_baseline
    worker, frame, metadata, _, full = monitoring
    metadata = dict(metadata, prediction_type='regression', protected_attributes=None)
    baseline = compute_baseline(frame, metadata, window_size=20)
    database = CapturedDatabase(baseline, metadata)
    normal = deepcopy(full); normal['payload'] = normal['payload'][20:40]
    for batch, effective in [(full, 'critical'), (normal, 'critical'), (normal, 'green')]:
        assert worker.process_batch(batch, None, database)
        record = latest_vitals(database)
        assert record[2] is None
        assert json.loads(record[9])['statistical_parity']['availability'] == 'NOT_APPLICABLE'
        assert json.loads(record[8])['Vitals_Engine']['status'] == effective
    decision = next(record for query, record in reversed(database.writes) if 'INSERT INTO governance_decisions' in query)
    assert decision[5] == 'INSUFFICIENT_EVIDENCE' and decision[7] is None


def test_actual_worker_empty_queue_loop_evaluates_timeout_without_new_batch(monitoring, monkeypatch):
    worker, _, metadata, baseline, full = monitoring
    clock = Clock()
    class Database(CapturedDatabase):
        def close(self):
            self.closed = True
    database = Database(baseline, metadata)
    normal = deepcopy(full); normal['payload'] = normal['payload'][20:40]
    worker.build_engine_and_graph(full['modelId'], baseline, metadata)[2].heartbeat.clock = clock.now
    assert worker.process_batch(normal, None, database)
    count = sum('INSERT INTO model_vitals' in query for query, _ in database.writes)
    class EmptyQueue:
        calls = 0
        closed = False
        def ping(self):
            return True
        def lindex(self, *args):
            return None
        def blmove(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                clock.advance(minutes=11)
                return None
            raise KeyboardInterrupt()
        def close(self):
            self.closed = True
    queue = EmptyQueue()
    monkeypatch.setattr(worker, 'REDIS_URL', 'redis://isolated-fixture')
    monkeypatch.setattr(worker.redis, 'from_url', lambda _: queue)
    monkeypatch.setattr(worker, 'get_db_connection', lambda: database)
    def no_backoff(_):
        pytest.fail('Unexpected error/backoff in the isolated polling loop')
    monkeypatch.setattr(worker.time, 'sleep', no_backoff)
    worker.main()
    assert queue.calls == 2 and queue.closed and database.closed
    assert sum('INSERT INTO model_vitals' in query for query, _ in database.writes) == count
    decision = next(record for query, record in reversed(database.writes) if 'INSERT INTO governance_decisions' in query)
    assert decision[5] == 'TELEMETRY_TIMEOUT'


@pytest.fixture
def governance_dsn(isolated_dsn, monkeypatch):
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    import setup_database
    config = conninfo_to_dict(isolated_dsn)
    name = config['dbname'] + '_governance'
    with psycopg.connect(make_conninfo(isolated_dsn, dbname='postgres'), autocommit=True) as admin:
        assert admin.execute('SELECT count(*) FROM pg_database WHERE datname=%s', (name,)).fetchone()[0] == 0
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            for attribute, value in {'DB_HOST':config['host'], 'DB_PORT':config['port'], 'DB_NAME':name,
                                     'DB_USER':config['user'], 'DB_PASSWORD':''}.items():
                monkeypatch.setattr(setup_database, attribute, value)
            assert setup_database.setup_database()
            yield make_conninfo(isolated_dsn, dbname=name)
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


def test_real_sql_restart_idle_dedup_configuration_and_api(governance_dsn, monitoring, monkeypatch):
    import psycopg
    import dbapi
    from fastapi.encoders import jsonable_encoder
    worker, _, metadata, baseline, original = monitoring
    clock = Clock()
    first, second = 'isolated_task2_a', 'isolated_task2_b'
    with psycopg.connect(governance_dsn, autocommit=True) as connection:
        # Keep simulated observations inside the API's real 24-hour SQL window.
        clock.value = connection.execute('SELECT CURRENT_TIMESTAMP').fetchone()[0]
        for model_id in (first, second):
            connection.execute('INSERT INTO model_baselines(model_id,baseline,metadata,version) VALUES (%s,%s,%s,%s)',
                (model_id,json.dumps(baseline),json.dumps(metadata),'v1'))
    normal = deepcopy(original); normal['modelId'] = first; normal['payload'] = normal['payload'][20:40]
    warning = deepcopy(original); warning['modelId'] = first; warning['payload'] = warning['payload'][:20]
    critical = deepcopy(original); critical['modelId'] = first
    worker.build_engine_and_graph(first, baseline, metadata)[2].heartbeat.clock = clock.now
    records = []
    def fresh_process_checkpoint():
        environment = dict(os.environ, GUARDRAIL_TEST_DB_DSN=governance_dsn,
                           PYTHONPATH=str(Path(worker.__file__).parent),
                           GUARDRAIL_TEST_CLOCK=clock.now().isoformat(), GUARDRAIL_TEST_MODEL=first)
        code = """
import json,os,psycopg
from datetime import datetime
import worker_auditor as w
with psycopg.connect(os.environ['GUARDRAIL_TEST_DB_DSN']) as c:
    w.restore_observed_runtimes(c)
    for r in w.wdag_runtime_cache.values():
        r['heartbeat'].clock=lambda:datetime.fromisoformat(os.environ['GUARDRAIL_TEST_CLOCK'])
    assert w.check_idle_heartbeats(c)==[]
    print('CHECKPOINT='+json.dumps(w.runtime_checkpoint(w.wdag_runtime_cache[os.environ['GUARDRAIL_TEST_MODEL']])))
"""
        child = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code],
            env=environment, capture_output=True, text=True, check=True, timeout=30)
        return json.loads(next(line.split('=',1)[1] for line in child.stdout.splitlines() if line.startswith('CHECKPOINT=')))
    with psycopg.connect(governance_dsn) as connection:
        def run(batch):
            # Each scenario is new evidence, rather than a replay of one ID.
            batch = deepcopy(batch)
            batch['batchId'] = f"{batch['batchId']}:{len(records)}"
            assert worker.process_batch(batch, None, connection)
            row = connection.execute('SELECT status,metrics,wdag_trace FROM model_vitals WHERE model_id=%s ORDER BY time DESC LIMIT 1', (batch['modelId'],)).fetchone()
            decision = connection.execute('SELECT diagnosis,severity,confidence,recommended_action FROM governance_decisions WHERE model_id=%s ORDER BY time DESC LIMIT 1', (batch['modelId'],)).fetchone()
            records.append(dict(model=batch['modelId'], status=row[0],
                raw={name:entry['value'] for name,entry in row[1].items() if isinstance(entry,dict) and 'value' in entry},
                threshold={name:entry['status'] for name,entry in row[1].items() if isinstance(entry,dict) and 'status' in entry},
                direct=row[2]['Data_Stream']['direct_status'], effective=row[2]['Vitals_Engine']['status'],
                heartbeat=row[2]['Data_Stream']['heartbeat'], history=row[1]['_runtime_state']['metric_history'],
                diagnosis=decision[0], severity=decision[1], confidence=decision[2], action=decision[3]))
            clock.advance(seconds=1)
            return row
        assert run(normal)[0] == 'normal'
        assert run(warning)[2]['Vitals_Engine']['status'] == 'warning'
        assert run(critical)[2]['Vitals_Engine']['status'] == 'critical'
        run(critical)
        assert run(normal)[2]['Data_Stream']['status'] == 'critical'
        before = worker.runtime_checkpoint(worker.wdag_runtime_cache[first])
        assert fresh_process_checkpoint() == before
        worker.wdag_runtime_cache.clear()
        worker.restore_observed_runtimes(connection)
        restored = worker.wdag_runtime_cache[first]
        restored['heartbeat'].clock = clock.now
        assert worker.runtime_checkpoint(restored) == before
        invalid = deepcopy(normal); invalid['payload'][0]['inputFeatures']['x'] = 'invalid'
        assert worker.process_batch(invalid, None, connection) is False
        assert worker.runtime_checkpoint(worker.wdag_runtime_cache[first]) == before
        gap = deepcopy(normal)
        for event in gap['payload']:
            event['inputFeatures']['group'] = 0
        assert run(gap)[2]['Data_Stream']['status'] == 'critical'
        assert run(normal)[2]['Vitals_Engine']['status'] == 'green'
        clock.advance(minutes=5)
        other = deepcopy(normal); other['modelId'] = second
        worker.build_engine_and_graph(second, baseline, metadata)[2].heartbeat.clock = clock.now
        assert run(other)[2]['Vitals_Engine']['status'] == 'green'
        count = connection.execute('SELECT count(*) FROM model_vitals').fetchone()[0]
        clock.advance(minutes=6)
        assert worker.check_idle_heartbeats(connection) == [first]
        assert worker.wdag_runtime_cache[second]['graph'].nodes['Data_Stream'].status == 'green'
        assert connection.execute('SELECT count(*) FROM model_vitals').fetchone()[0] == count
        timeout = connection.execute('SELECT diagnosis,confidence,metrics_json FROM governance_decisions WHERE model_id=%s ORDER BY time DESC LIMIT 1',(first,)).fetchone()
        assert timeout[0] == 'TELEMETRY_TIMEOUT' and timeout[1] is None
        assert timeout[2]['evidence_freshness'] == 'historical'
        assert fresh_process_checkpoint() == worker.runtime_checkpoint(worker.wdag_runtime_cache[first])
        worker.wdag_runtime_cache.clear()
        worker.restore_observed_runtimes(connection)
        for runtime in worker.wdag_runtime_cache.values():
            runtime['heartbeat'].clock = clock.now
        assert worker.check_idle_heartbeats(connection) == []
        assert connection.execute("SELECT count(*) FROM governance_decisions WHERE batch_id LIKE 'heartbeat:%'").fetchone()[0] == 1
        clock.advance(seconds=1)  # Recovery is chronologically after the timeout transition.
        assert run(normal)[2]['Data_Stream']['heartbeat']['transition'] == 'recovered'
        assert worker.wdag_runtime_cache[first]['graph'].nodes['Vitals_Engine'].status == 'green'
        connection.execute('UPDATE model_baselines SET version=%s WHERE model_id=%s',('v2',second))
        connection.commit()
        run(other)
        assert all(len(history) == 1 for history in worker.wdag_runtime_cache[second]['persistence'].metric_history.values())
        changed = deepcopy(baseline); changed['baseline_summary']['psi']['mean'] += 0.001
        connection.execute('UPDATE model_baselines SET baseline=%s WHERE model_id=%s',(json.dumps(changed),second))
        connection.commit()
        run(other)
        assert all(len(history) == 1 for history in worker.wdag_runtime_cache[second]['persistence'].metric_history.values())
        # Real abnormal inputs and corresponding model predictions, not injected metrics.
        import joblib
        import pandas as pd
        model = joblib.load(metadata['model_artifact_path'])
        abnormal = deepcopy(critical)
        for event in abnormal['payload']:
            event['inputFeatures']['x'] = 2.0
            features = pd.DataFrame([event['inputFeatures']])[['x', 'z']]
            event['prediction']['value'] = float(model.predict(features)[0])
        row = run(abnormal)
        assert row[0] == 'critical' and row[1]['ood_score']['value'] == pytest.approx(0.5)
        assert records[-1]['diagnosis'] == 'SYSTEMIC_DATA_DRIFT'
        run(normal)
        assert run(normal)[2]['Vitals_Engine']['status'] == 'green'
    monkeypatch.setattr(dbapi,'get_db_connection',lambda:psycopg.connect(governance_dsn))
    latest = dbapi.get_latest_governance(model_id=first)
    assert latest['diagnosis'] == 'NORMAL'
    encoded = json.loads(json.dumps(jsonable_encoder(latest), allow_nan=False))
    assert encoded['decision_json']['confidence_semantics'].startswith('rule_derived')
    history = dbapi.get_governance_history(model_id=first,limit=100,hours=24)
    idle = next(row for row in history if row['diagnosis'] == 'TELEMETRY_TIMEOUT')
    assert idle['confidence'] is None
    print('WORKER_SEQUENCE', json.dumps(records, allow_nan=False))
