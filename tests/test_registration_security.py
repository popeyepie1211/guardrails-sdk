"""Trusted fixtures only. SQL checks require the guarded disposable test DSN."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import secrets
import threading
import socket
import subprocess
import sys
import time
from urllib.parse import urlparse
from unittest.mock import patch

import httpx
import joblib
import numpy as np
import pandas as pd
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest
from sklearn.linear_model import LinearRegression, LogisticRegression

import dbapi
import baseline_initializer as initializer
from guardrail_ai.core import artifact_storage as storage
from guardrail_ai.core.api_keys import verify_api_key
from guardrail_ai.core.database import database_settings, connect_database
from tests.test_optional_vitals_schema import isolated_dsn


def request(data=None, files=None, token=None, **kwargs):
    async def execute():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dbapi.app), base_url='http://isolated') as client:
            headers = {'Authorization': 'Bearer ' + token} if token is not None else {}
            return await client.post('/api/models/register', data=data, files=files, headers=headers, **kwargs)
    return asyncio.run(execute())


@pytest.mark.parametrize('configured,supplied,status', [(None,None,503), ('',None,503), ('trusted',None,401), ('trusted','wrong',401)])
@pytest.mark.parametrize('root_path',['','/mounted'])
def test_authorization_precedes_body_parsing_and_all_side_effects(monkeypatch, configured, supplied, status, root_path):
    if configured is None:
        monkeypatch.delenv('GUARDRAIL_REGISTRATION_TOKEN', raising=False)
    else:
        monkeypatch.setenv('GUARDRAIL_REGISTRATION_TOKEN', configured)
    def forbidden(*a, **k):
        pytest.fail('Unauthorized request reached registration side effects')
    monkeypatch.setattr(dbapi, 'registration_transaction', forbidden)
    monkeypatch.setattr(storage, '_validate_joblib_bytes', forbidden)
    monkeypatch.setattr(dbapi, 'generate_api_key', forbidden)
    async def execute():
        scope = {'type':'http','asgi':{'version':'3.0'},'http_version':'1.1','method':'POST',
                 'path':root_path+'/api/models/register','root_path':root_path,'raw_path':b'/api/models/register','query_string':b'',
                 'headers':[(b'authorization', ('Bearer '+supplied).encode())] if supplied else [],
                 'server':('isolated',80),'client':('isolated',1),'scheme':'http'}
        messages = []
        async def receive():
            pytest.fail('Unauthorized upload body was read')
        async def send(message):
            messages.append(message)
        await dbapi.app(scope, receive, send)
        assert messages[0]['status'] == status
    asyncio.run(execute())


def test_authorized_upload_size_limits_before_and_during_stream(monkeypatch):
    monkeypatch.setenv('GUARDRAIL_REGISTRATION_TOKEN', 'trusted')
    monkeypatch.setenv('MAX_REGISTRATION_REQUEST_MB', '1')
    async def execute():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dbapi.app), base_url='http://isolated') as client:
            headers = {'Authorization':'Bearer trusted','Content-Type':'multipart/form-data; boundary=fixture'}
            direct = await client.post('/api/models/register',headers=headers,content=b'x'*(1024*1024+1))
            assert direct.status_code == 413
            async def chunks():
                yield b'--fixture\r\nContent-Disposition: form-data; name="model_file"; filename="model.pkl"\r\n\r\n'
                yield b'x'*(1024*1024+1)
                yield b'\r\n--fixture--\r\n'
            streamed = await client.post('/api/models/register',headers=headers,content=chunks())
            assert streamed.status_code == 413
    asyncio.run(execute())


def test_database_configuration_is_explicit_and_sanitized(monkeypatch):
    names = ('DB_HOST','DB_PORT','DB_NAME','DB_USER','DB_PASSWORD')
    for name in names:
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(RuntimeError, match='Explicit database configuration'):
        connect_database()
    values = dict(DB_HOST='127.0.0.1',DB_PORT='54321',DB_NAME='isolated',DB_USER='postgres',DB_PASSWORD='')
    assert database_settings(values)['port'] == 54321
    for port in ('bad','0','65536'):
        with pytest.raises(RuntimeError, match='DB_PORT'):
            database_settings(dict(values,DB_PORT=port))
    def rejected(**kwargs):
        raise psycopg.OperationalError('credential-that-must-not-leak')
    monkeypatch.setattr(psycopg,'connect',rejected)
    with pytest.raises(RuntimeError) as failure:
        connect_database(values)
    assert 'credential-that-must-not-leak' not in str(failure.value)


def test_python_database_callers_use_the_same_explicit_target(monkeypatch):
    import worker_auditor as worker
    import setup_database
    values=dict(DB_HOST='127.0.0.1',DB_PORT='54321',DB_NAME='isolated',DB_USER='postgres',DB_PASSWORD='')
    for name,value in values.items():
        monkeypatch.setenv(name,value)
        monkeypatch.setattr(worker,name,value)
        monkeypatch.setattr(setup_database,name,value)
    calls=[]
    sentinel=object()
    monkeypatch.setattr(psycopg,'connect',lambda **kwargs:calls.append(kwargs) or sentinel)
    assert dbapi.get_db_connection() is sentinel
    assert worker.get_db_connection() is sentinel
    assert initializer.connect_database() is sentinel
    assert setup_database.connect_database(values) is sentinel
    assert len(calls)==4 and all(item==database_settings(values) for item in calls)


def test_backend_connection_errors_do_not_expose_credentials(monkeypatch):
    def failed(): raise RuntimeError('credential-that-must-not-leak')
    monkeypatch.setattr(dbapi,'get_db_connection',failed)
    async def execute():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=dbapi.app),base_url='http://isolated') as client:
            for path in ('/health','/api/models'):
                response=await client.get(path)
                assert response.status_code in {500,503}
                assert 'credential-that-must-not-leak' not in response.text
    asyncio.run(execute())


@pytest.mark.parametrize('defect',['missing','invalid'])
def test_ingestion_rejects_bad_database_config_before_redis(tmp_path, defect):
    root=Path(__file__).resolve().parents[1]
    environment=dict(os.environ,DB_HOST='127.0.0.1',DB_PORT='54321',DB_NAME='isolated',DB_USER='postgres',
                     DB_PASSWORD='',API_KEY_PEPPER=secrets.token_urlsafe(32),
                     DOTENV_CONFIG_PATH=str(tmp_path/'absent.env'))
    if defect=='missing': environment.pop('DB_USER',None)
    else: environment['DB_PORT']='invalid-private-value'
    result=subprocess.run(['node',str(root/'ingestion-server.js')],cwd=tmp_path,env=environment,
                          capture_output=True,text=True,timeout=10)
    assert result.returncode!=0
    assert ('Explicit database configuration' if defect=='missing' else 'DB_PORT must be') in result.stderr
    assert environment['API_KEY_PEPPER'] not in result.stdout+result.stderr
    assert 'invalid-private-value' not in result.stderr


@pytest.fixture(scope='module')
def registration_dsn():
    # Reuse the existing guard without widening its allowed targets.
    guard = isolated_dsn.__wrapped__()
    options = conninfo_to_dict(guard)
    name = options['dbname'] + '_registration'
    dsn = make_conninfo(guard, dbname=name)
    import setup_database
    settings = {'DB_HOST':options['host'],'DB_PORT':options['port'],'DB_NAME':name,
                'DB_USER':options['user'],'DB_PASSWORD':options.get('password','')}
    with psycopg.connect(make_conninfo(guard,dbname='postgres'),autocommit=True) as admin:
        assert admin.execute('SELECT count(*) FROM pg_database WHERE datname=%s',(name,)).fetchone()[0] == 0
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(name)))
        try:
            with patch.multiple(setup_database, **settings):
                assert setup_database.setup_database()
            yield dsn
        finally:
            admin.execute(sql.SQL('DROP DATABASE {}').format(sql.Identifier(name)))


@pytest.fixture
def registration(registration_dsn, tmp_path, monkeypatch):
    options = conninfo_to_dict(registration_dsn)
    for name,key in [('DB_HOST','host'),('DB_PORT','port'),('DB_NAME','dbname'),('DB_USER','user')]:
        monkeypatch.setenv(name, options[key])
    monkeypatch.setenv('DB_PASSWORD', options.get('password',''))
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv('GUARDRAIL_REGISTRATION_TOKEN', token)
    monkeypatch.setenv('API_KEY_PEPPER', secrets.token_urlsafe(32))
    root = tmp_path/'artifacts'
    monkeypatch.setattr(storage,'ARTIFACT_STORAGE_ROOT',str(root))
    monkeypatch.setattr(dbapi,'ARTIFACT_STORAGE_ROOT',str(root))
    rng = np.random.default_rng(73)
    frame = pd.DataFrame({'x':np.linspace(-2,2,40),'z':rng.normal(size=40),'group':np.arange(40)%2})
    def fixture(kind='binary'):
        model = LogisticRegression().fit(frame[['x','z']], (frame.x + frame.z > 0).astype(int)) if kind=='binary' else LinearRegression().fit(frame[['x','z']], 2*frame.x+frame.z+5)
        history = frame.copy()
        history['prediction'] = model.predict_proba(frame[['x','z']])[:,1] if kind=='binary' else model.predict(frame[['x','z']])
        buffer = io.BytesIO(); joblib.dump(model,buffer)
        data = dict(model_id='task3_'+secrets.token_hex(6),model_name='Isolated trusted fixture',domain='standard',
                    prediction_type=kind,feature_columns='["x","z"]',numerical_features='["x","z"]',
                    categorical_features='[]',quasi_identifier_columns='[]')
        files = {'model_file':('model.joblib',buffer.getvalue()),
                 'historical_data_file':('history.csv',history.to_csv(index=False).encode()),
                 'shap_background_file':('background.csv',history[['x','z']].to_csv(index=False).encode())}
        return data, files
    return dict(dsn=registration_dsn,root=root,token=token,fixture=fixture)


def counts(registration, model_id):
    with psycopg.connect(registration['dsn']) as conn:
        return [conn.execute(sql.SQL('SELECT count(*) FROM {} WHERE model_id=%s').format(sql.Identifier(table)),(model_id,)).fetchone()[0]
                for table in ('models','model_baselines','model_api_keys')]


@pytest.mark.parametrize('kind,protected,privacy',[('binary',True,True),('binary',False,False),('regression',False,False)])
def test_real_valid_registration_optional_vitals_and_worker(registration, kind, protected, privacy, monkeypatch):
    data,files = registration['fixture'](kind)
    if protected:
        data['protected_attributes'] = '{"type":"categorical","columns":["group"]}'
    if privacy:
        data['quasi_identifier_columns'] = '["group"]'
    response = request(data,files,registration['token'])
    assert response.status_code == 201, response.status_code
    assert response.headers['cache-control']=='no-store'
    result = response.json(); key = result['api_key']
    assert counts(registration,data['model_id']) == [1,1,1]
    with psycopg.connect(registration['dsn']) as conn:
        baseline,metadata = conn.execute('SELECT baseline,metadata FROM model_baselines WHERE model_id=%s',(data['model_id'],)).fetchone()
        stored = conn.execute('SELECT api_key_hash FROM model_api_keys WHERE model_id=%s',(data['model_id'],)).fetchone()[0]
        assert verify_api_key(key,stored) and key not in stored
        assert key not in json.dumps([baseline,metadata])
        assert registration['token'] not in json.dumps([baseline,metadata])
        assert baseline['baseline_summary']['shap_importance']['semantics'] == 'feature_attribution_entropy_v1'
        frame = pd.read_csv(io.BytesIO(files['historical_data_file'][1]))
        batch = {'batchId':'isolated-registration','modelId':data['model_id'],'payload':[
            {'inputFeatures':row.drop('prediction').to_dict(),'prediction':{'value':float(row.prediction)}} for _,row in frame.iterrows()]}
        import worker_auditor as worker
        worker.wdag_runtime_cache.clear()
        assert worker.process_batch(batch,None,conn)
        assert conn.execute('SELECT count(*) FROM model_vitals WHERE model_id=%s',(data['model_id'],)).fetchone()[0] == 1
    assert any(item['model_id']==data['model_id'] for item in dbapi.list_models())
    assert dbapi.get_model_status(data['model_id'])['registered']


@pytest.mark.parametrize('defect',['empty_numerical','missing_background','missing_column','nonfinite','feature_order',
    'not_model','inference_failure','background_representation','shap_failure','required_baseline','legacy_semantics','bad_filename','path_escape'])
def test_invalid_registration_has_no_key_records_or_orphan_artifacts(registration, monkeypatch, defect):
    data,files = registration['fixture']()
    if defect=='empty_numerical': data['numerical_features']='[]'
    elif defect=='missing_background': del files['shap_background_file']
    elif defect=='missing_column': data['feature_columns']='["missing"]'
    elif defect=='nonfinite': files['historical_data_file']=('history.csv',files['historical_data_file'][1].replace(b'-2.0,',b'inf,',1))
    elif defect=='feature_order': data['feature_columns']='["z","x"]'
    elif defect=='not_model':
        buffer=io.BytesIO(); joblib.dump({'trusted':'not a model'},buffer); files['model_file']=('model.joblib',buffer.getvalue())
    elif defect=='inference_failure':
        model=LogisticRegression().fit(np.arange(30).reshape(10,3),np.arange(10)%2)
        buffer=io.BytesIO(); joblib.dump(model,buffer); files['model_file']=('model.joblib',buffer.getvalue())
    elif defect=='background_representation':
        background=pd.read_csv(io.BytesIO(files['shap_background_file'][1])); background['x']='not numeric'
        files['shap_background_file']=('background.csv',background.to_csv(index=False).encode())
    elif defect=='shap_failure':
        monkeypatch.setattr(dbapi,'compute_shap_for_batch',lambda *a,**k:{'available':False})
    elif defect in {'required_baseline','legacy_semantics'}:
        original=dbapi.compute_baseline
        def changed(*args,**kwargs):
            baseline=original(*args,**kwargs)
            if defect=='required_baseline': baseline['baseline_summary']['psi']={'mean':None,'std':None,'status':'unavailable'}
            else: baseline['baseline_summary']['shap_importance']['semantics']='legacy'
            return baseline
        monkeypatch.setattr(dbapi,'compute_baseline',changed)
    elif defect=='bad_filename': files['model_file']=('../outside.joblib',files['model_file'][1])
    elif defect=='path_escape': data['model_id']='../escape'
    def issued(): pytest.fail('Invalid registration issued a key')
    monkeypatch.setattr(dbapi,'generate_api_key',issued)
    response=request(data,files,registration['token'])
    assert response.status_code==422, (defect,response.status_code)
    assert 'api_key' not in response.json()
    assert counts(registration,data['model_id'])==[0,0,0]
    assert not registration['root'].exists() or list(registration['root'].iterdir())==[]


@pytest.mark.parametrize('stage',['baseline','persistence','artifact'])
def test_failure_cleanup_and_retry(registration, monkeypatch, stage):
    data,files=registration['fixture']()
    target={'baseline':'compute_baseline','persistence':'save_baseline_to_db','artifact':'save_background_artifact'}[stage]
    original=getattr(dbapi,target)
    def failed(*a,**k): raise RuntimeError('sensitive-configuration-must-not-leak')
    monkeypatch.setattr(dbapi,target,failed)
    response=request(data,files,registration['token'])
    assert response.status_code in {422,503}
    assert 'sensitive-configuration' not in response.text
    assert counts(registration,data['model_id'])==[0,0,0]
    assert list(registration['root'].iterdir())==[]
    monkeypatch.setattr(dbapi,target,original)
    assert request(data,files,registration['token']).status_code==201


def test_concurrent_duplicate_preserves_winner_artifacts_and_key(registration, monkeypatch):
    data,files=registration['fixture']()
    entered=threading.Event(); release=threading.Event()
    original=dbapi.compute_baseline
    def paused(*args,**kwargs):
        entered.set()
        assert release.wait(20)
        return original(*args,**kwargs)
    monkeypatch.setattr(dbapi,'compute_baseline',paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner=pool.submit(request,data,files,registration['token'])
        try:
            assert entered.wait(20)
            loser=pool.submit(request,data,files,registration['token'])
            assert loser.result(20).status_code==409
        finally:
            release.set()
        assert winner.result(30).status_code==201
    snapshot={str(p):p.read_bytes() for p in registration['root'].rglob('*') if p.is_file()}
    with psycopg.connect(registration['dsn']) as conn:
        before=conn.execute('SELECT api_key_hash FROM model_api_keys WHERE model_id=%s',(data['model_id'],)).fetchone()[0]
    assert request(data,files,registration['token']).status_code==409
    assert {str(p):p.read_bytes() for p in registration['root'].rglob('*') if p.is_file()}==snapshot
    with psycopg.connect(registration['dsn']) as conn:
        assert conn.execute('SELECT api_key_hash FROM model_api_keys WHERE model_id=%s',(data['model_id'],)).fetchone()[0]==before
        with pytest.raises(initializer.DuplicateRegistrationError):
            initializer.save_baseline_to_db(data['model_id'],'overwrite','finance','v2',{}, {},connection=conn)
    assert counts(registration,data['model_id'])==[1,1,1]


def test_preexisting_orphan_artifacts_are_never_cleaned(registration):
    data,files=registration['fixture']()
    directory=registration['root']/data['model_id']; directory.mkdir(parents=True)
    marker=directory/'existing'; marker.write_bytes(b'preexisting')
    assert request(data,files,registration['token']).status_code==409
    assert marker.read_bytes()==b'preexisting'
    assert counts(registration,data['model_id'])==[0,0,0]


@pytest.mark.parametrize('combined',[True,False])
def test_supported_preprocessing_paths_are_registration_ready(registration, combined):
    from sklearn.pipeline import Pipeline
    from sklearn.preprocessing import StandardScaler
    data,files=registration['fixture']()
    frame=pd.read_csv(io.BytesIO(files['historical_data_file'][1]))
    features=frame[['x','z']]; labels=(frame.x+frame.z>0).astype(int)
    pipeline=Pipeline([('scale',StandardScaler()),('model',LogisticRegression())]).fit(features,labels)
    frame['prediction']=pipeline.predict_proba(features)[:,1]
    files['historical_data_file']=('history.csv',frame.to_csv(index=False).encode())
    model=pipeline if combined else pipeline[-1]
    buffer=io.BytesIO(); joblib.dump(model,buffer); files['model_file']=('model.joblib',buffer.getvalue())
    if not combined:
        buffer=io.BytesIO(); joblib.dump(pipeline[:-1],buffer)
        files['preprocessor_file']=('preprocessor.joblib',buffer.getvalue())
    assert request(data,files,registration['token']).status_code==201


def test_ambiguous_commit_retains_artifacts_without_exposing_key(registration, monkeypatch):
    from contextlib import contextmanager
    data,files=registration['fixture']()
    original=dbapi.registration_transaction
    @contextmanager
    def lost_ack(*args,**kwargs):
        with original(*args,**kwargs) as conn:
            yield conn
        raise RuntimeError('isolated lost commit acknowledgement')
    monkeypatch.setattr(dbapi,'registration_transaction',lost_ack)
    response=request(data,files,registration['token'])
    assert response.status_code==503 and 'api_key' not in response.json()
    assert counts(registration,data['model_id'])==[1,1,1]
    assert list(registration['root'].rglob('model.joblib'))
    monkeypatch.setattr(dbapi,'registration_transaction',original)
    assert request(data,files,registration['token']).status_code==409


def test_failure_after_sql_inserts_rolls_back_every_record(registration, monkeypatch):
    data,files=registration['fixture']()
    original=dbapi.save_baseline_to_db
    def failed_after_inserts(*args,**kwargs):
        original(*args,**kwargs)
        raise psycopg.OperationalError('isolated persistence failure after inserts')
    monkeypatch.setattr(dbapi,'save_baseline_to_db',failed_after_inserts)
    assert request(data,files,registration['token']).status_code==503
    assert counts(registration,data['model_id'])==[0,0,0]
    assert list(registration['root'].iterdir())==[]
    monkeypatch.setattr(dbapi,'save_baseline_to_db',original)
    assert request(data,files,registration['token']).status_code==201


def test_real_cli_sdk_redis_worker_journey(registration, tmp_path):
    redis_url = os.getenv('GUARDRAIL_TEST_REDIS_URL')
    if not redis_url:
        pytest.skip('Explicit disposable Redis URL required for live journey')
    parsed = urlparse(redis_url)
    assert parsed.hostname == '127.0.0.1' and parsed.port not in {None,6379}
    import redis
    queue = redis.from_url(redis_url,decode_responses=True)
    assert queue.dbsize() == 0, 'Journey requires an empty dedicated Redis instance'
    root = Path(__file__).resolve().parents[1]
    package = Path(os.getenv('GUARDRAIL_TEST_PACKAGE_ROOT',str(root)))
    project = tmp_path/'developer'; project.mkdir()
    data,files = registration['fixture']()
    config = {key:json.loads(value) if key.endswith('_features') or key in {'feature_columns','quasi_identifier_columns'} else value
              for key,value in data.items()}
    def port():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0)); return sock.getsockname()[1]
    api_port,ingest_port = port(),port()
    config['apiBaseUrl'] = f'http://127.0.0.1:{api_port}'
    for field,(name,content) in files.items():
        (project/name).write_bytes(content); config[field]=name
    (project/'guardrail.config.json').write_text(json.dumps(config),encoding='utf-8')
    (project/'package.json').write_text('{"private":true,"type":"module"}',encoding='utf-8')
    install = subprocess.run(['npm.cmd','install','--offline','--ignore-scripts','--no-audit','--no-fund',str(package)],
        cwd=project,capture_output=True,text=True,timeout=60)
    assert install.returncode == 0, 'Offline local package installation failed'
    environment = dict(os.environ,PYTHONPATH=str(root),PYTHONDONTWRITEBYTECODE='1',
        ARTIFACT_STORAGE_ROOT=str(registration['root']),REDIS_URL=redis_url,PORT=str(ingest_port),WORKER_TIMEOUT='1')
    environment.pop('GUARDRAIL_REGISTRATION_TOKEN',None)
    processes=[]; logs=[]
    def start(command,env):
        log=(tmp_path/f'service-{len(processes)}.log').open('w',encoding='utf-8'); logs.append(log)
        proc=subprocess.Popen(command,cwd=tmp_path,env=env,stdout=log,stderr=subprocess.STDOUT)
        processes.append(proc)
    def until(fn,seconds=30):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            try:
                value=fn()
                if value: return value
            except (httpx.TransportError,KeyError): pass
            time.sleep(0.1)
        pytest.fail('Isolated journey stage timed out')
    try:
        start([sys.executable,'-B','-m','uvicorn','dbapi:app','--host','127.0.0.1','--port',str(api_port)],
              dict(environment,GUARDRAIL_REGISTRATION_TOKEN=registration['token']))
        start(['node',str(root/'ingestion-server.js')],environment)
        with httpx.Client(timeout=30) as http:
            base=config['apiBaseUrl']; ingest=f'http://127.0.0.1:{ingest_port}'
            until(lambda:http.get(base+'/health').status_code==200)
            until(lambda:http.get(ingest+'/health').status_code==200)
            assert http.post(base+'/api/models/register').status_code==401
            assert http.post(base+'/api/models/register',headers={'Authorization':'Bearer incorrect'}).status_code==401
            cli=subprocess.run(['npx.cmd','guardrail','register'],cwd=project,
                env=dict(environment,GUARDRAIL_REGISTRATION_TOKEN=registration['token']),capture_output=True,text=True,timeout=60)
            assert cli.returncode==0, 'Real CLI registration failed'
            key=cli.stdout.split('API Key:\n',1)[1].strip().splitlines()[0].strip()
            assert key.startswith('gr_') and cli.stdout.count(key)==1
            assert registration['token'] not in cli.stdout+cli.stderr
            assert http.get(base+f"/api/models/{data['model_id']}/status").json()['baseline_ready']
            with psycopg.connect(registration['dsn']) as conn:
                stored=conn.execute('SELECT api_key_hash FROM model_api_keys WHERE model_id=%s',(data['model_id'],)).fetchone()[0]
                assert verify_api_key(key,stored)
            rejected=http.post(ingest+'/v1/ingest',headers={'X-API-KEY':registration['token']},
                json={'batchId':'wrong-credential-type','modelId':data['model_id'],'payload':[{}]})
            assert rejected.status_code==401 and queue.llen('vitals_queue')==0
            app = '''import {Guardrail} from 'guardrails-sdk';
import {readFileSync} from 'node:fs';
const rows=JSON.parse(readFileSync('predictions.json','utf8'));
const sdk=new Guardrail();
sdk.init({modelId:process.env.MODEL_ID,apiKey:process.env.MODEL_KEY,endpoint:process.env.INGEST_URL,
  domain:'standard',predictionType:'binary',modelVersion:'v1',batchSize:1000,flushIntervalMs:60000,maxRetries:0});
const statuses=[]; sdk.transport.api.interceptors.response.use(r=>{statuses.push(r.status);return r;});
const model=sdk.wrap({predict:async(inputs,value)=>value});
for(const row of rows){const {prediction,...inputs}=row;await model.predict(inputs,prediction);}
const sent=await sdk.flush();await sdk.shutdown();
if(sent!==true)process.exitCode=1;
console.log('HTTP_STATUSES='+JSON.stringify(statuses));
'''
            (project/'app.mjs').write_text(app,encoding='utf-8')
            frame=pd.read_csv(io.BytesIO(files['historical_data_file'][1]))
            (project/'predictions.json').write_text(frame.to_json(orient='records'),encoding='utf-8')
            sent=subprocess.run(['node','app.mjs'],cwd=project,
                env=dict(environment,MODEL_ID=data['model_id'],MODEL_KEY=key,INGEST_URL=ingest+'/v1/ingest'),
                capture_output=True,text=True,timeout=30)
            assert sent.returncode==0 and 'HTTP_STATUSES=[201]' in sent.stdout
            assert key not in sent.stdout+sent.stderr
            assert queue.llen('vitals_queue')==1
            queued=queue.lindex('vitals_queue',0)
            assert key not in queued and registration['token'] not in queued
            start([sys.executable,'-B',str(root/'worker_auditor.py')],environment)
            def persisted():
                with psycopg.connect(registration['dsn']) as conn:
                    return conn.execute('SELECT count(*) FROM model_vitals WHERE model_id=%s',(data['model_id'],)).fetchone()[0]==1
            until(persisted)
            assert queue.llen('vitals_queue')==0 and queue.llen('vitals_dead_letter')==0
            assert any(row['model_id']==data['model_id'] for row in http.get(base+'/api/models').json())
            vitals=http.get(base+'/api/vitals/latest',params={'model_id':data['model_id']})
            governance=http.get(base+'/api/governance/latest',params={'model_id':data['model_id']})
            assert vitals.status_code==governance.status_code==200
            assert vitals.json()['metrics']['shap_importance']['availability']=='AVAILABLE'
            for path in ('/api/vitals/history','/api/governance/history'):
                history=http.get(base+path,params={'model_id':data['model_id']})
                assert history.status_code==200
                assert history.json() and all(row['model_id']==data['model_id'] for row in history.json())
            before={str(p):p.read_bytes() for p in registration['root'].rglob('*') if p.is_file()}
            duplicate=subprocess.run(['npx.cmd','guardrail','register'],cwd=project,
                env=dict(environment,GUARDRAIL_REGISTRATION_TOKEN=registration['token']),capture_output=True,text=True,timeout=30)
            assert duplicate.returncode==1 and '409' in duplicate.stderr
            assert {str(p):p.read_bytes() for p in registration['root'].rglob('*') if p.is_file()}==before
            with psycopg.connect(registration['dsn']) as conn:
                assert conn.execute('SELECT api_key_hash FROM model_api_keys WHERE model_id=%s',(data['model_id'],)).fetchone()[0]==stored
            for path in project.rglob('*'):
                if path.is_file() and 'node_modules' not in path.parts:
                    assert key.encode() not in path.read_bytes() and registration['token'].encode() not in path.read_bytes()
            print('ISOLATED_JOURNEY: CLI HTTP 201; SDK HTTP 201; real Redis consumed; real worker vitals/governance; model APIs 200; duplicate 409')
    finally:
        for proc in reversed(processes):
            proc.terminate()
            try: proc.wait(timeout=10)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
        for log in logs: log.close()
        queue.delete('vitals_queue:'+data['model_id'])
        for name in ('vitals_queue','vitals_dead_letter'):
            for entry in queue.lrange(name,0,-1):
                if json.loads(entry).get('modelId')==data['model_id']:
                    queue.lrem(name,0,entry)
        queue.close()
