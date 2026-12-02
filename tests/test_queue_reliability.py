"""Real Redis/SQL and worker subprocesses; only failure boundaries are injected."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse
from unittest.mock import patch

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest
import redis

from tests.test_measurement_integrity import monitoring
from tests.test_optional_vitals_schema import isolated_dsn

QUEUES = ('vitals_queue', 'vitals_processing', 'vitals_dead_letter')
TABLES = ('model_vitals','governance_decisions','shap_summary','node_status_history','heartbeat_log','processed_batches')
ROOT = Path(__file__).resolve().parents[1]


def until(check, timeout=30):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        result=check()
        if result: return result
        time.sleep(.1)
    pytest.fail('Disposable reliability check timed out')


@pytest.fixture(scope='module')
def queue_dsn():
    dsn=isolated_dsn.__wrapped__(); config=conninfo_to_dict(dsn)
    name=config['dbname']+'_queue'
    import setup_database
    with psycopg.connect(make_conninfo(dsn,dbname='postgres'),autocommit=True) as admin:
        assert admin.execute('SELECT count(*) FROM pg_database WHERE datname=%s',(name,)).fetchone()[0]==0
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with patch.multiple(setup_database,DB_HOST=config['host'],DB_PORT=config['port'],DB_NAME=name,
                                DB_USER=config['user'],DB_PASSWORD=config.get('password','')):
                assert setup_database.setup_database()
            yield make_conninfo(dsn,dbname=name)
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


@pytest.fixture
def pipeline(queue_dsn, monitoring, tmp_path, monkeypatch):
    url=os.getenv('GUARDRAIL_TEST_REDIS_URL',''); parsed=urlparse(url)
    if not url: pytest.skip('Explicit disposable Redis URL required')
    assert parsed.hostname=='127.0.0.1' and parsed.port not in {None,6379}
    q=redis.from_url(url,decode_responses=True)
    assert q.dbsize()==0, 'Use a dedicated empty Redis instance'
    worker,_,metadata,baseline,batch=monitoring
    model='task4_'+secrets.token_hex(6); batch=deepcopy(batch); batch['modelId']=model
    config=conninfo_to_dict(queue_dsn)
    env=dict(os.environ,PYTHONPATH=str(ROOT),PYTHONDONTWRITEBYTECODE='1',REDIS_URL=url,WORKER_TIMEOUT='1',
             DB_HOST=config['host'],DB_PORT=config['port'],DB_NAME=config['dbname'],DB_USER=config['user'],
             DB_PASSWORD=config.get('password',''),API_KEY_PEPPER=secrets.token_urlsafe(32),
             DOTENV_CONFIG_PATH=str(tmp_path/'absent.env'))
    from guardrail_ai.core.api_keys import generate_api_key,hash_api_key
    monkeypatch.setenv('API_KEY_PEPPER',env['API_KEY_PEPPER']); key=generate_api_key()
    with psycopg.connect(queue_dsn) as conn:
        conn.execute('INSERT INTO models(model_id,model_name,domain) VALUES (%s,%s,%s)',(model,'fixture',metadata['domain']))
        conn.execute('INSERT INTO model_baselines(model_id,baseline,metadata,version) VALUES (%s,%s,%s,%s)',
                     (model,json.dumps(baseline),json.dumps(metadata),'v1'))
        conn.execute('INSERT INTO model_api_keys(model_id,api_key_hash) VALUES (%s,%s)',(model,hash_api_key(key)))
    clock=tmp_path/'clock'; clock.write_text(datetime.now(timezone.utc).isoformat())
    state=dict(dsn=queue_dsn,q=q,w=worker,batch=batch,model=model,tmp=tmp_path,env=env,key=key,
               clock=clock,processes=[],logs=[],evidence={})
    try: yield state
    finally:
        for proc in reversed(state['processes']):
            if proc.poll() is None: proc.terminate()
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
        for log in state['logs']: log.close()
        # Only these test-owned keys in the explicitly dedicated disposable server.
        q.delete(*QUEUES); q.close()


def counts(p):
    result={name:p['q'].llen(name) if p['q'].type(name) in {'list','none'} else 'wrongtype' for name in QUEUES}
    with psycopg.connect(p['dsn']) as conn:
        for name in TABLES:
            result[name]=conn.execute(sql.SQL('SELECT count(*) FROM {} WHERE model_id=%s').format(sql.Identifier(name)),(p['model'],)).fetchone()[0]
    return result


def record(p, name, **states):
    p['evidence'][name]=states
    (p['tmp']/'counts.json').write_text(json.dumps(p['evidence']),encoding='utf-8')


def start_worker(p, mode='normal'):
    number=len(p['processes']); marker=p['tmp']/f'marker-{number}'; release=p['tmp']/f'release-{number}'
    code='''import os,time
from pathlib import Path
from datetime import datetime,timedelta
import worker_auditor as w
mode=os.environ['TEST_MODE']; marker=Path(os.environ['TEST_MARKER']); release=Path(os.environ['TEST_RELEASE'])
original_clock=w.HeartbeatMonitor
class ControlledClock(original_clock):
    def __init__(self,*a,**k):
        super().__init__(*a,**k);self.ticks=0;self.clock=self.now
    def now(self):
        self.ticks+=1
        return datetime.fromisoformat(Path(os.environ['TEST_CLOCK']).read_text())+timedelta(microseconds=self.ticks)
w.HeartbeatMonitor=ControlledClock
original_connection=w.get_db_connection
class Connection:
    in_batch=False; fired=False
    def __init__(self,c): self.connection=c
    def __getattr__(self,name): return getattr(self.connection,name)
    def commit(self):
        if mode=='before' and self.in_batch:
            marker.touch()
            while not release.exists():time.sleep(.05)
        self.connection.commit()
        if mode=='ambiguous' and self.in_batch and not self.fired:
            self.fired=True;marker.touch();raise RuntimeError('isolated lost commit acknowledgement')
w.get_db_connection=lambda:Connection(original_connection())
original_process=w.process_batch
def process(batch,r,c,**kwargs):
    c.in_batch=True
    try:return original_process(batch,r,c,**kwargs)
    finally:c.in_batch=False
w.process_batch=process
original_redis=w.redis.from_url
def redis_client(*a,**k):
    client=original_redis(*a,**k);ack=client.lrem
    def lrem(*args,**kwargs):
        if mode=='after':
            marker.touch()
            while not release.exists():time.sleep(.05)
        return ack(*args,**kwargs)
    client.lrem=lrem;return client
w.redis.from_url=redis_client
raise SystemExit(w.main())
'''
    appname=f"{p['model']}-{number}"
    environment=dict(p['env'],TEST_MODE=mode,TEST_MARKER=str(marker),TEST_RELEASE=str(release),
                     TEST_CLOCK=str(p['clock']),PGAPPNAME=appname)
    log=(p['tmp']/f'worker-{number}.log').open('w',encoding='utf-8');p['logs'].append(log)
    proc=subprocess.Popen([sys.executable,'-B','-X','utf8','-c',code],cwd=p['tmp'],env=environment,stdout=log,stderr=subprocess.STDOUT)
    p['processes'].append(proc)
    return proc,marker,release,appname


def enqueue(p,batch=None):
    raw=json.dumps(batch or p['batch'],allow_nan=False)
    p['q'].lpush(QUEUES[0],raw)


def completed(p,vitals=1,dead=0):
    snapshot=counts(p)
    return snapshot if (snapshot[QUEUES[0]]==snapshot[QUEUES[1]]==0
                        and snapshot[QUEUES[2]]==dead and snapshot['model_vitals']==vitals) else None


@pytest.mark.parametrize('stage',['before','after','ambiguous'])
def test_real_worker_crash_and_commit_ambiguity(pipeline,stage):
    p=pipeline; enqueue(p);before=counts(p)
    proc,marker,_,_=start_worker(p,stage);until(marker.exists)
    claimed=counts(p)
    assert claimed[QUEUES[0]]==0 and claimed[QUEUES[1]]==1
    assert claimed['model_vitals']==(0 if stage=='before' else 1)
    if stage!='ambiguous':
        proc.terminate();proc.wait(10);start_worker(p)
    after=until(lambda:completed(p))
    assert [after[name] for name in TABLES]==[1,1,2,3,1,1]
    record(p,stage,before=before,claimed=claimed,after=after)


def test_database_connection_loss_preserves_claim_until_restart(pipeline):
    p=pipeline;enqueue(p);before=counts(p)
    proc,marker,release,appname=start_worker(p,'before');until(marker.exists)
    with psycopg.connect(p['dsn'],autocommit=True) as admin:
        assert admin.execute('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name=%s',(appname,)).fetchone()[0]
    release.touch();assert proc.wait(15)==1
    failed=counts(p);assert failed[QUEUES[1]]==1 and failed['model_vitals']==failed['processed_batches']==0
    start_worker(p);after=until(lambda:completed(p));record(p,'database-loss',before=before,failed=failed,after=after)


def test_dead_letter_destination_failure_and_following_valid_work(pipeline):
    p=pipeline;p['q'].set(QUEUES[2],'test-owned unavailable destination')
    p['q'].lpush(QUEUES[0],'not-json');enqueue(p)
    start_worker(p)
    until(lambda:p['q'].llen(QUEUES[1])==1)
    time.sleep(.2);failed=counts(p)
    assert failed[QUEUES[0]]==1 and failed['model_vitals']==0
    p['q'].delete(QUEUES[2])  # Only the test-owned wrong-type sentinel.
    after=until(lambda:completed(p,dead=1));assert p['q'].lrange(QUEUES[2],0,-1)==['not-json']
    record(p,'dead-letter-failure',failed=failed,after=after)


def test_replay_conflict_invalid_and_single_worker_ownership(pipeline):
    p=pipeline;enqueue(p);enqueue(p);first_worker,_,_,_=start_worker(p)
    first=until(lambda:completed(p));assert first['processed_batches']==first['governance_decisions']==1
    second,_,_,_=start_worker(p);assert second.wait(15)==1
    conflict=deepcopy(p['batch']);conflict['payload'][0]['prediction']['value']+=.01
    enqueue(p,conflict)
    after=until(lambda:completed(p,dead=1));assert after['model_vitals']==after['processed_batches']==1
    invalid=deepcopy(p['batch']);invalid['batchId']='invalid-new-id';invalid['payload'][0]['inputFeatures']['x']='invalid'
    enqueue(p,invalid);after=until(lambda:completed(p,dead=2))
    assert after['model_vitals']==after['governance_decisions']==1
    with psycopg.connect(p['dsn']) as conn:
        metadata=conn.execute('SELECT metadata FROM model_baselines WHERE model_id=%s',(p['model'],)).fetchone()[0]
        conn.execute("UPDATE model_baselines SET metadata=metadata-'shap_background_path' WHERE model_id=%s",(p['model'],))
    missing=deepcopy(p['batch']);missing['batchId']='missing-required-evidence';enqueue(p,missing)
    until(lambda:completed(p,dead=3) or first_worker.poll() is not None)
    unavailable=counts(p);assert unavailable[QUEUES[2]]==3 and unavailable['model_vitals']==1
    with psycopg.connect(p['dsn']) as conn:
        conn.execute('UPDATE model_baselines SET metadata=%s WHERE model_id=%s',(json.dumps(metadata),p['model']))
    p['q'].lmove(QUEUES[2],QUEUES[0],'LEFT','LEFT')  # Operator repair/replay of this uncommitted ID only.
    repaired=until(lambda:completed(p,vitals=2,dead=2))
    assert repaired['processed_batches']==repaired['governance_decisions']==2
    record(p,'duplicates-conflicts-invalid',after_duplicate=first,after_invalid=after,unavailable=unavailable,repaired=repaired)


def test_governance_history_duplicates_recovery_and_atomic_failure(pipeline):
    p=pipeline;w=p['w'];normal=deepcopy(p['batch']);normal['payload']=normal['payload'][20:40]
    warning=deepcopy(p['batch']);warning['payload']=warning['payload'][:20]
    with psycopg.connect(p['dsn']) as conn:
        last=None
        for index,(batch,effective) in enumerate([(normal,'green'),(warning,'warning'),(p['batch'],'critical'),(normal,'critical'),(normal,'green')]):
            batch=deepcopy(batch);batch['batchId']=f'sequence-{index}'
            assert w.process_batch(batch,None,conn)
            expected=w.runtime_checkpoint(w.wdag_runtime_cache[p['model']])
            row_count=counts(p)
            assert w.wdag_runtime_cache[p['model']]['graph'].nodes['Vitals_Engine'].status==effective
            assert w.process_batch(batch,None,conn)
            assert w.runtime_checkpoint(w.wdag_runtime_cache[p['model']])==expected
            assert counts(p)==row_count
            last=expected
        failed=deepcopy(normal);failed['batchId']='judge-transaction-failure'
        with patch.object(w.DigitalJudge,'judge',side_effect=RuntimeError('isolated governance failure')):
            assert w.process_batch(failed,None,conn) is False
        assert counts(p)==row_count and w.runtime_checkpoint(w.wdag_runtime_cache[p['model']])==last
        with patch.object(w,'persist_governance_decision',side_effect=RuntimeError('isolated failure after SQL inserts')):
            assert w.process_batch(failed,None,conn) is False
        assert counts(p)==row_count and w.runtime_checkpoint(w.wdag_runtime_cache[p['model']])==last
        assert w.process_batch(failed,None,conn)
    after=counts(p);assert after['processed_batches']==after['model_vitals']==after['governance_decisions']==6
    record(p,'governance-continuity',after=after)


def test_oldest_inflight_entries_precede_new_pending_work(pipeline):
    p=pipeline
    for index in range(3):
        batch=deepcopy(p['batch']);batch['batchId']=f'ordered-{index}'
        if index:batch['payload']=batch['payload'][20:40]
        enqueue(p,batch)
    for _ in range(2):p['q'].blmove(QUEUES[0],QUEUES[1],1,src='RIGHT',dest='LEFT')
    before=counts(p);start_worker(p);after=until(lambda:completed(p,vitals=3))
    with psycopg.connect(p['dsn']) as conn:
        trace=conn.execute('SELECT wdag_trace FROM model_vitals WHERE model_id=%s ORDER BY time DESC LIMIT 1',(p['model'],)).fetchone()[0]
    assert trace['Data_Stream']['status']=='green'
    assert trace['Data_Stream']['direct_history']==['critical','green','green']
    record(p,'recovery-order',before=before,after=after)


def test_heartbeat_silence_replay_and_recovery_with_real_queue(pipeline):
    p=pipeline;batch=deepcopy(p['batch']);batch['payload']=batch['payload'][20:40]
    enqueue(p,batch);start_worker(p);until(lambda:completed(p))
    original=datetime.fromisoformat(p['clock'].read_text());p['clock'].write_text((original+timedelta(minutes=11)).isoformat())
    def timeout():
        with psycopg.connect(p['dsn']) as c:
            return c.execute("SELECT count(*) FROM governance_decisions WHERE model_id=%s AND diagnosis='TELEMETRY_TIMEOUT'",(p['model'],)).fetchone()[0]==1
    until(timeout);silent=counts(p);enqueue(p,batch);until(lambda:completed(p))
    assert counts(p)==silent  # Replay does not count as new heartbeat activity.
    batch['batchId']='new-evidence-after-silence';enqueue(p,batch);after=until(lambda:completed(p,vitals=2))
    assert after['governance_decisions']==3 and after['processed_batches']==2
    record(p,'heartbeat',silent=silent,recovered=after)


def test_migration_historical_guard_and_cross_model_identity(pipeline):
    p=pipeline;w=p['w'];model=p['model'];batch=p['batch']
    with psycopg.connect(p['dsn']) as conn:
        assert w.process_batch(batch,None,conn)
        before=counts(p)
        for _ in range(2):conn.execute((ROOT/'migrations/002_batch_processing.sql').read_text(),prepare=False)
        conn.commit();assert counts(p)==before
        assert conn.execute("SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name='processed_batches'").fetchone()[0]==0
        with pytest.raises(psycopg.errors.UniqueViolation):
            with conn.transaction():
                conn.execute('INSERT INTO processed_batches SELECT * FROM processed_batches WHERE model_id=%s',(model,))
        # Simulate pre-migration committed history with no trustworthy digest.
        conn.execute('DELETE FROM processed_batches WHERE model_id=%s',(model,));conn.commit()
        assert w.process_batch(batch,None,conn) is False
        assert counts(p)['model_vitals']==1
        other=model+'_other'
        conn.execute('INSERT INTO model_baselines(model_id,baseline,metadata,version) SELECT %s,baseline,metadata,version FROM model_baselines WHERE model_id=%s',(other,model));conn.commit()
        other_batch=deepcopy(batch);other_batch['modelId']=other
        assert w.process_batch(other_batch,None,conn)
        assert conn.execute('SELECT count(*) FROM processed_batches WHERE model_id=%s AND batch_id=%s',(other,batch['batchId'])).fetchone()[0]==1


def test_authenticated_ingestion_one_enqueue_and_redis_failure(pipeline):
    p=pipeline
    with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    log=(p['tmp']/'ingestion.log').open('w',encoding='utf-8');p['logs'].append(log)
    server=subprocess.Popen(['node',str(ROOT/'ingestion-server.js')],cwd=p['tmp'],env=dict(p['env'],PORT=str(port)),stdout=log,stderr=subprocess.STDOUT);p['processes'].append(server)
    with httpx.Client(timeout=5) as http:
        def healthy():
            try:return http.get(f'http://127.0.0.1:{port}/health').status_code==200
            except httpx.TransportError:return False
        until(healthy);url=f'http://127.0.0.1:{port}/v1/ingest'
        for key,model in [(None,p['model']),('incorrect',p['model']),(p['key'],'unknown-model')]:
            body=deepcopy(p['batch']);body['modelId']=model
            assert http.post(url,json=body,headers={'X-API-KEY':key} if key else {}).status_code==401
            assert p['q'].dbsize()==0
        p['q'].set(QUEUES[0],'test-owned unavailable destination')
        assert http.post(url,json=p['batch'],headers={'X-API-KEY':p['key']}).status_code==500
        p['q'].delete(QUEUES[0])
        assert http.post(url,json=dict(p['batch'],apiKey=p['key'])).status_code==201
        assert p['q'].keys('*')==[QUEUES[0]]
        raw=p['q'].lindex(QUEUES[0],0);assert p['key'] not in raw and 'apiKey' not in json.loads(raw)
        start_worker(p);after=until(lambda:completed(p));record(p,'authenticated-delivery',after=after)
