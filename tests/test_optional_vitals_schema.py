"""Opt-in integration tests; never use a deployment database DSN."""
import json
import os
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from baseline_initializer import compute_baseline
from tests.test_measurement_integrity import monitoring

MIGRATION = Path(__file__).resolve().parents[1] / 'migrations' / '001_optional_vitals.sql'


@pytest.fixture
def isolated_dsn():
    dsn = os.getenv('GUARDRAIL_TEST_DB_DSN')
    if not dsn:
        pytest.skip('Explicit disposable PostgreSQL/TimescaleDB DSN not provided')
    options = conninfo_to_dict(dsn)
    if (not options.get('dbname', '').startswith('guardrail_task12')
            or options.get('host') != '127.0.0.1'
            or options.get('port', '5432') == '5432'):
        pytest.fail('Refusing non-disposable or default-port database')
    return dsn


def test_setup_migration_and_actual_optional_worker_persistence(isolated_dsn, monitoring, monkeypatch):
    import setup_database
    import dbapi
    worker, frame, metadata, _, batch = monitoring
    options = conninfo_to_dict(isolated_dsn)
    for attribute, key in [('DB_HOST', 'host'), ('DB_PORT', 'port'), ('DB_NAME', 'dbname'), ('DB_USER', 'user')]:
        monkeypatch.setattr(setup_database, attribute, options[key])
    monkeypatch.setattr(setup_database, 'DB_PASSWORD', '')
    assert setup_database.setup_database() is True
    migration = MIGRATION.read_text(encoding='utf-8')
    with psycopg.connect(isolated_dsn, autocommit=True) as connection:
        columns = dict(connection.execute("SELECT column_name,is_nullable FROM information_schema.columns WHERE table_schema='public' AND table_name='model_vitals'").fetchall())
        assert columns['fairness'] == columns['privacy'] == 'YES'
        assert all(columns[name] == 'NO' for name in ['stability', 'security', 'transparency'])
        # Emulate the actual previous contract before testing its upgrade.
        connection.execute('ALTER TABLE model_vitals ALTER COLUMN fairness SET NOT NULL, ALTER COLUMN privacy SET NOT NULL')
        connection.execute("INSERT INTO models(model_id,model_name,domain) VALUES ('isolated_legacy','fixture','standard')")
        connection.execute("INSERT INTO model_api_keys(model_id,api_key_hash) VALUES ('isolated_legacy','fixture_hash_only')")
        connection.execute("INSERT INTO model_vitals(time,model_id,fairness,stability,security,privacy,transparency,status,wdag_trace,metrics,sample_size) VALUES (NOW(),'isolated_legacy',0.8,0.9,0.7,0.6,0.5,'normal','{}','{\"legacy\":true}',10)")
        previous = connection.execute("SELECT * FROM model_vitals WHERE model_id='isolated_legacy'").fetchall()
        indexes = connection.execute("SELECT indexname,indexdef FROM pg_indexes WHERE tablename='model_vitals' ORDER BY indexname").fetchall()
        for _ in range(2):
            connection.execute(migration, prepare=False)
        assert connection.execute("SELECT * FROM model_vitals WHERE model_id='isolated_legacy'").fetchall() == previous
        assert connection.execute("SELECT indexname,indexdef FROM pg_indexes WHERE tablename='model_vitals' ORDER BY indexname").fetchall() == indexes
        assert connection.execute("SELECT api_key_hash FROM model_api_keys WHERE model_id='isolated_legacy'").fetchone()[0] == 'fixture_hash_only'
        assert connection.execute("SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name='model_vitals'").fetchone()[0] == 1
        metadata = dict(metadata, protected_attributes=None, quasi_identifier_columns=[])
        baseline = compute_baseline(frame, metadata, window_size=20)
        connection.execute('INSERT INTO model_baselines(model_id,baseline,metadata,version) VALUES (%s,%s,%s,%s)',
                           (batch['modelId'], json.dumps(baseline), json.dumps(metadata), 'v1'))
    with psycopg.connect(isolated_dsn) as connection:
        assert worker.process_batch(batch, None, connection) is True
    monkeypatch.setattr(dbapi, 'get_db_connection', lambda: psycopg.connect(isolated_dsn))
    latest = dbapi.get_latest_vitals(model_id=batch['modelId'])
    assert latest['fairness'] is None and latest['privacy'] is None
    assert latest['metrics']['statistical_parity']['availability'] == 'NOT_APPLICABLE'
    assert latest['metrics']['privacy_score']['availability'] == 'NOT_APPLICABLE'
    assert all(isinstance(latest[name], float) for name in ('stability', 'security', 'transparency'))
    history = dbapi.get_vitals_history(model_id=batch['modelId'], limit=10, hours=24)
    assert history[0]['fairness'] is None and history[0]['metrics'] == latest['metrics']
    assert history[0]['batch_id'] == batch['batchId']
    registry = next(row for row in dbapi.list_models() if row['model_id'] == batch['modelId'])
    assert registry['privacy'] is None and registry['metrics'] == latest['metrics']
    stats = dbapi.get_statistics(model_id=batch['modelId'], hours=24)
    assert stats['avg_fairness'] is None and stats['fairness_measurements'] == 0
    with psycopg.connect(isolated_dsn, autocommit=True) as connection:
        decision = connection.execute('SELECT diagnosis,governance_health FROM governance_decisions WHERE model_id=%s', (batch['modelId'],)).fetchone()
        assert decision[0] != 'NORMAL' and decision[1] != 'HEALTHY'
        with pytest.raises(psycopg.errors.NotNullViolation):
            connection.execute("INSERT INTO model_vitals(time,model_id,stability,security,transparency,status,wdag_trace,metrics) VALUES (NOW(),'invalid',NULL,1,1,'normal','{}','{}')")


def test_migration_fails_safely_when_table_missing(isolated_dsn):
    name = conninfo_to_dict(isolated_dsn)['dbname'] + '_missing'
    with psycopg.connect(make_conninfo(isolated_dsn, dbname='postgres'), autocommit=True) as admin:
        assert admin.execute('SELECT count(*) FROM pg_database WHERE datname=%s', (name,)).fetchone()[0] == 0
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with psycopg.connect(make_conninfo(isolated_dsn, dbname=name), autocommit=True) as connection:
                with pytest.raises(psycopg.errors.RaiseException, match='Prerequisite missing'):
                    connection.execute(MIGRATION.read_text(encoding='utf-8'), prepare=False)
                connection.rollback()
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))
