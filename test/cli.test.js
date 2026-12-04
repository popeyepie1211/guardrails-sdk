import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { createServer } from 'node:http';
import { mkdtemp, readFile, readdir, rm, truncate, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';

const cli = resolve('bin/guardrail.js');
const operatorToken = randomBytes(32).toString('hex');

async function run(cwd, ...args) {
  return runWithEnv(cwd, args, { GUARDRAIL_REGISTRATION_TOKEN: operatorToken });
}

async function runWithEnv(cwd, args, environment, nodeArgs = []) {
  return new Promise((resolveRun, reject) => {
    const child = spawn(process.execPath, [...nodeArgs, cli, ...args], {
      cwd, env: { ...process.env, ...environment },
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });
    child.on('error', reject);
    child.on('close', (code) => resolveRun({ code, stdout, stderr }));
  });
}

async function project(fn) {
  const dir = await mkdtemp(join(tmpdir(), 'guardrail-cli-'));
  try {
    await writeFile(join(dir, 'model.joblib'), 'mock model');
    await writeFile(join(dir, 'history.csv'), 'age,prediction\n21,1\n');
    const config = {
      apiBaseUrl: 'http://127.0.0.1:1',
      model_id: 'test_model',
      model_name: 'Test Model',
      domain: 'standard',
      prediction_type: 'binary',
      feature_columns: ['age'],
      numerical_features: ['age'],
      categorical_features: [],
      quasi_identifier_columns: ['age'],
      model_file: 'model.joblib',
      historical_data_file: 'history.csv',
    };
    const save = () => writeFile(join(dir, 'guardrail.config.json'), JSON.stringify(config));
    return await fn({ dir, config, save });
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
}

async function mockServer(reply, fn) {
  let request;
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    request = { method: req.method, url: req.url, headers: req.headers, body: Buffer.concat(chunks).toString() };
    const result = await reply(request, req.socket);
    if (!result) return;
    res.writeHead(result.status, { 'content-type': 'application/json', ...result.headers });
    if (result.stallBody) return res.write('{');
    res.end(typeof result.body === 'string' ? result.body : JSON.stringify(result.body));
  });
  await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen));
  try {
    return await fn(`http://127.0.0.1:${server.address().port}`, () => request);
  } finally {
    await new Promise((resolveClose) => server.close(resolveClose));
  }
}

test('help works without a config', async () => {
  await project(async ({ dir }) => {
    const result = await run(dir, '--help');
    assert.equal(result.code, 0);
    assert.match(result.stdout, /guardrail register/);
  });
});

test('required config fields and files fail before any request', async () => {
  await project(async ({ dir, config, save }) => {
    let result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /Create guardrail.config.json/);

    delete config.model_id;
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /model_id is required/);

    config.model_id = 'test_model';
    config.model_file = 'missing.joblib';
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /model_file is missing or unreadable/);

    config.model_file = 'model.joblib';
    config.historical_data_file = 'missing.csv';
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /historical_data_file is missing or unreadable/);

    config.historical_data_file = 'history.txt';
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /historical_data_file must have a .csv extension/);

    config.historical_data_file = 'history.csv';
    config.model_file = 'model.txt';
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /model_file must have a .joblib or .pkl extension/);

    config.model_file = 'model.joblib';
    config.apiKey = 'should-not-be-saved';
    await save();
    result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /Never put an API key/);
    assert.doesNotMatch(result.stderr, /should-not-be-saved/);
  });
});

test('registration sends backend multipart fields and prints key once without writing it', async () => {
  const apiKey = `gr_${randomBytes(16).toString('hex')}`;
  await mockServer(() => ({ status: 201, body: { model_id: 'test_model', api_key: apiKey } }), async (base, getRequest) => {
    await project(async ({ dir, config, save }) => {
      config.apiBaseUrl = base;
      config.model_version = 'v2';
      config.prediction_column = 'prediction';
      config.protected_attributes = { type: 'categorical', columns: ['group'] };
      config.preprocessor_file = 'preprocessor.pkl';
      config.shap_background_file = 'background.csv';
      await writeFile(join(dir, 'preprocessor.pkl'), 'mock preprocessor');
      await writeFile(join(dir, 'background.csv'), 'age\n21\n');
      await save();
      const before = await readdir(dir);
      const configBefore = await readFile(join(dir, 'guardrail.config.json'), 'utf8');

      const result = await run(dir, 'register');
      assert.equal(result.code, 0, result.stderr);
      assert.equal(getRequest().headers.authorization, `Bearer ${operatorToken}`);
      assert.ok(!getRequest().body.includes(operatorToken));
      assert.match(result.stdout, /Model registered successfully/);
      assert.equal(result.stdout.split(apiKey).length - 1, 1);
      assert.match(result.stdout, /shown only once/);
      assert.equal(result.stderr, '');
      assert.deepEqual(await readdir(dir), before);
      assert.equal(await readFile(join(dir, 'guardrail.config.json'), 'utf8'), configBefore);
      for (const name of before) {
        assert.doesNotMatch(await readFile(join(dir, name), 'utf8'), new RegExp(apiKey));
      }

      const request = getRequest();
      assert.equal(request.method, 'POST');
      assert.equal(request.url, '/api/models/register');
      assert.match(request.headers['content-type'], /^multipart\/form-data; boundary=/);
      assert.equal(Number(request.headers['content-length']), Buffer.byteLength(request.body));
      for (const field of [
        'model_id', 'model_name', 'domain', 'prediction_type', 'feature_columns',
        'numerical_features', 'categorical_features', 'quasi_identifier_columns',
        'protected_attributes', 'model_version', 'prediction_column', 'model_file',
        'historical_data_file', 'preprocessor_file', 'shap_background_file',
      ]) {
        assert.ok(request.body.includes(`name="${field}"`), `missing ${field}`);
      }
      assert.ok(request.body.includes('["age"]'));
      assert.ok(request.body.includes('filename="model.joblib"'));
      assert.ok(request.body.includes('filename="history.csv"'));
    });
  });
});

for (const [label, status, body, expected] of [
  ['duplicate', 409, { detail: 'duplicate' }, /already exists.*409/],
  ['unauthorized', 401, { detail: operatorToken }, /authorization failed.*401/],
  ['forbidden', 403, { detail: operatorToken }, /authorization failed.*403/],
  ['validation', 422, { detail: 'Invalid domain' }, /Invalid domain/],
  ['server', 500, { detail: 'internal error' }, /HTTP 500/],
  ['malformed success', 201, { model_id: 'test_model' }, /incomplete success response/],
]) {
  test(`${label} response exits unsuccessfully`, async () => {
    await mockServer(() => ({ status, body }), async (base) => {
      await project(async ({ dir, config, save }) => {
        config.apiBaseUrl = base;
        await save();
        const result = await run(dir, 'register');
        assert.equal(result.code, 1);
        assert.match(result.stderr, expected);
        assert.doesNotMatch(result.stdout, /API Key:/);
        assert.ok(!result.stderr.includes(operatorToken));
      });
    });
  });
}

test('connection failure is actionable and does not print a key', async () => {
  await project(async ({ dir, save }) => {
    await save();
    const result = await run(dir, 'register');
    assert.equal(result.code, 1);
    assert.match(result.stderr, /check model status before retrying/);
    assert.doesNotMatch(result.stdout, /API Key:/);
  });
});

test('operator credential is required from environment and rejected in config', async () => {
  await project(async ({ dir, config, save }) => {
    await save();
    const missing = await runWithEnv(dir, ['register'], { GUARDRAIL_REGISTRATION_TOKEN: undefined });
    assert.equal(missing.code, 2);
    assert.match(missing.stderr, /Set GUARDRAIL_REGISTRATION_TOKEN/);
    config.registrationToken = operatorToken;
    await save();
    const unsafe = await run(dir, 'register');
    assert.equal(unsafe.code, 2);
    assert.ok(!unsafe.stderr.includes(operatorToken));
  });
});

test('registration never forwards operator credentials through redirects', async () => {
  await mockServer(() => ({ status: 201, body: {} }), async (target, targetRequest) => {
    await mockServer(() => ({ status: 307, headers: { location: target }, body: {} }), async (base) => {
      await project(async ({ dir, config, save }) => {
        config.apiBaseUrl = base;
        await save();
        const result = await run(dir, 'register');
        assert.equal(result.code, 1);
        assert.equal(targetRequest(), undefined);
        assert.ok(!result.stderr.includes(operatorToken));
      });
    });
  });
});

test('server validation errors cannot echo the operator credential', async () => {
  await mockServer(() => ({ status: 422, body: { detail: `Invalid ${operatorToken}` } }), async (base) => {
    await project(async ({ dir, config, save }) => {
      config.apiBaseUrl = base;
      config.quasi_identifier_columns = [];
      await save();
      const result = await run(dir, 'register');
      assert.equal(result.code, 1);
      assert.match(result.stderr, /HTTP 422/);
      assert.ok(!result.stderr.includes(operatorToken));
    });
  });
});

test('operator credentials require HTTPS outside loopback development', async () => {
  await project(async ({ dir, config, save }) => {
    config.apiBaseUrl = 'http://registration.example.invalid';
    await save();
    const result = await run(dir, 'register');
    assert.equal(result.code, 2);
    assert.match(result.stderr, /HTTPS/);
    assert.ok(!result.stderr.includes(operatorToken));
  });
});

test('individual and aggregate limits reject oversized artifacts before reading them', async () => {
  await project(async ({ dir, config, save }) => {
    const probe = join(dir, 'fail-on-artifact-read.cjs');
    await writeFile(probe, `
      const fs = require('node:fs/promises');
      for (const name of ['open', 'readFile']) {
        const original = fs[name];
        fs[name] = (path, ...args) => {
          if (/\\.(joblib|pkl|csv)$/i.test(path)) process.exit(91);
          return original(path, ...args);
        };
      }
      require('node:module').syncBuiltinESMExports();
    `);
    const MiB = 1024 * 1024;
    const runLimited = () => runWithEnv(dir, ['register'], {
      GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
      MAX_ARTIFACT_SIZE_MB: '1',
      MAX_REGISTRATION_REQUEST_MB: '1',
    }, ['--require', probe]);
    await save();
    await truncate(join(dir, 'model.joblib'), MiB + 1);
    const individual = await runLimited();
    assert.equal(individual.code, 2);
    assert.match(individual.stderr, /model_file exceeds MAX_ARTIFACT_SIZE_MB/);

    await truncate(join(dir, 'model.joblib'), 512 * 1024);
    await truncate(join(dir, 'history.csv'), 2 * 1024);
    for (const [field, name] of Object.entries({
      preprocessor_file: 'preprocessor.pkl', shap_background_file: 'background.csv'
    })) {
      config[field] = name;
      await writeFile(join(dir, name), '');
      await truncate(join(dir, name), 255 * 1024);
    }
    await save();
    const aggregate = await runLimited();
    assert.equal(aggregate.code, 2);
    assert.match(aggregate.stderr, /MAX_REGISTRATION_REQUEST_MB.*including overhead/);
  });
});

test('registration allows a slow successful response within the configured deadline', async () => {
  const apiKey = `gr_${randomBytes(16).toString('hex')}`;
  await mockServer(async () => {
    await new Promise(resolve => setTimeout(resolve, 120));
    return { status: 201, body: { model_id: 'test_model', api_key: apiKey } };
  }, async base => {
    await project(async ({ dir, config, save }) => {
      config.apiBaseUrl = base;
      await save();
      const result = await runWithEnv(dir, ['register'], {
        GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
        GUARDRAIL_REGISTRATION_TIMEOUT_MS: '2000',
      });
      assert.equal(result.code, 0, result.stderr);
      assert.equal(result.stdout.split(apiKey).length - 1, 1);
    });
  });
});

test('registration streams the encoded upload body without buffering it again', async () => {
  const apiKey = `gr_${randomBytes(16).toString('hex')}`;
  const artifact = 'x'.repeat(256 * 1024);
  await mockServer(() => ({ status: 201, body: { model_id: 'test_model', api_key: apiKey } }), async (base, getRequest) => {
    await project(async ({ dir, config, save }) => {
      const probe = join(dir, 'reject-second-multipart-buffer.cjs');
      await writeFile(probe, `
        const original = Response.prototype.arrayBuffer;
        let reads = 0;
        Response.prototype.arrayBuffer = function () {
          if (++reads > 1) process.exit(91);
          return original.call(this);
        };
      `);
      await writeFile(join(dir, 'model.joblib'), artifact);
      config.apiBaseUrl = base;
      await save();
      const result = await runWithEnv(dir, ['register'], {
        GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
      }, ['--require', probe]);
      assert.equal(result.code, 0, result.stderr);
      const request = getRequest();
      assert.ok(request.body.includes(artifact));
      assert.equal(Number(request.headers['content-length']), Buffer.byteLength(request.body));
    });
  });
});

test('registration uses the default five-minute deadline and releases the timed-out connection', async () => {
  let attempts = 0;
  let closed;
  await mockServer((_request, socket) => {
    attempts++;
    closed = new Promise(resolveClose => socket.once('close', resolveClose));
  }, async base => {
    await project(async ({ dir, config, save }) => {
      const probe = join(dir, 'shorten-default-deadline.cjs');
      await writeFile(probe, `
        const original = AbortSignal.timeout;
        AbortSignal.timeout = (ms) => {
          if (ms !== 300_000) process.exit(91);
          return original(300);
        };
      `);
      config.apiBaseUrl = base;
      await save();
      const result = await runWithEnv(dir, ['register'], {
        GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
        GUARDRAIL_REGISTRATION_TIMEOUT_MS: undefined,
      }, ['--require', probe]);
      assert.equal(result.code, 1);
      assert.equal(attempts, 1);
      assert.match(result.stderr, /Registration timed out/);
      assert.ok(!result.stderr.includes(operatorToken));
      const timeout = AbortSignal.timeout(1000);
      const deadline = new Promise((_, reject) => {
        timeout.addEventListener('abort', () => reject(new Error('Timed-out socket remained open')), { once: true });
      });
      await Promise.race([closed, deadline]);
    });
  });
});

for (const phase of ['headers', 'body']) {
  test(`registration times out waiting for ${phase} without retrying or exposing secrets`, async () => {
    let attempts = 0;
    await mockServer(() => {
      attempts++;
      return phase === 'body' ? { status: 201, stallBody: true } : undefined;
    }, async base => {
      await project(async ({ dir, config, save }) => {
        config.apiBaseUrl = base;
        await save();
        const result = await runWithEnv(dir, ['register'], {
          GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
          GUARDRAIL_REGISTRATION_TIMEOUT_MS: '300',
        });
        assert.equal(result.code, 1);
        assert.equal(attempts, 1);
        assert.match(result.stderr, /timed out.*may have succeeded.*check model status.*before retrying/);
        assert.ok(!result.stderr.includes(operatorToken));
        assert.equal(result.stdout, '');
      });
    });
  });
}

test('registration rejects invalid and excessive timeout overrides locally', async () => {
  await project(async ({ dir, save }) => {
    await save();
    for (const timeout of ['0', '1.5', '3600001']) {
      const result = await runWithEnv(dir, ['register'], {
        GUARDRAIL_REGISTRATION_TOKEN: operatorToken,
        GUARDRAIL_REGISTRATION_TIMEOUT_MS: timeout,
      });
      assert.equal(result.code, 2);
      assert.match(result.stderr, /GUARDRAIL_REGISTRATION_TIMEOUT_MS must be a whole number/);
    }
  });
});
