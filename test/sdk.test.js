import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { DataBuffer } from '../src/buffer.js';
import { Transport } from '../src/transport.js';
import guardrail, { Guardrail } from '../src/index.js';
import { SDK_VERSION } from '../src/constants.js';
const packageJson = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));

async function endpoint(t, respond) {
  const requests = [];
  const server = createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    requests.push({ headers: request.headers, body: JSON.parse(Buffer.concat(chunks).toString()) });
    const { status, body } = respond(requests.length);
    response.writeHead(status, { 'Content-Type': 'application/json' });
    response.end(JSON.stringify(body));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  return { url: `http://127.0.0.1:${server.address().port}/v1/ingest`, requests };
}

test('buffer pushes, manually flushes, and flushes at batch size', async () => {
  const sent = [];
  const buffer = new DataBuffer(batch => sent.push(batch), { batchSize: 2, flushIntervalMs: 1000 });
  buffer.push(1);
  assert.deepEqual(buffer.queue, [1]);
  await buffer.flush();
  assert.deepEqual(sent, [[1]]);
  buffer.push(2);
  buffer.push(3);
  await buffer.flush();
  assert.deepEqual(sent, [[1], [2, 3]]);
  await buffer.shutdown();
});

test('buffer flushes on timer and drops oldest on overflow', async () => {
  const sent = [];
  const timerBuffer = new DataBuffer(batch => sent.push(batch), { batchSize: 10, flushIntervalMs: 20 });
  timerBuffer.push('timer');
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.deepEqual(sent, [['timer']]);
  await timerBuffer.shutdown();

  const overflow = new DataBuffer(batch => sent.push(batch), {
    batchSize: 10, flushIntervalMs: 1000, maxQueueLimit: 2
  });
  const originalWarn = console.warn;
  console.warn = () => {};
  try {
    overflow.push(1);
    overflow.push(2);
    overflow.push(3);
  } finally {
    console.warn = originalWarn;
  }
  assert.deepEqual(overflow.queue, [2, 3]);
  await overflow.shutdown();
  assert.deepEqual(sent.at(-1), [2, 3]);
});

test('transport: 401 auth failure makes exactly one attempt and reports auth', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 401, body: { message: 'Unauthorized' } }));
  const failures = [];
  const transport = new Transport({ apiKey: 'wrong', modelId: 'model-a', endpoint: url,
    onError: (error, context) => failures.push({ error, status: error.response.status, context }) });
  assert.equal(await transport.sendBatch([{ eventId: 'one' }]), false);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].headers['x-api-key'], 'wrong');
  assert.deepEqual(failures.map(f => [f.status, f.context.type, f.context.modelId]), [[401, 'auth', 'model-a']]);
  assert.deepEqual(Object.keys(failures[0].error), ['response']);
  assert.doesNotMatch(JSON.stringify(failures[0].error), /wrong|headers|config/);
  assert.equal(failures[0].context.batchId, requests[0].body.batchId);
});

test('transport: 403 auth failure also makes exactly one attempt', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 403, body: { message: 'Forbidden' } }));
  const failures = [];
  const transport = new Transport({ apiKey: 'wrong', modelId: 'model-a', endpoint: url,
    onError: (_error, context) => failures.push(context.type) });
  assert.equal(await transport.sendBatch([{}]), false);
  assert.equal(requests.length, 1);
  assert.deepEqual(failures, ['auth']);
});

test('transport: 5xx retries after a real 1s delay, then succeeds', async t => {
  const { url, requests } = await endpoint(t, count => count === 1
    ? { status: 503, body: { message: 'unavailable' } }
    : { status: 201, body: { status: 'success' } });
  const failures = [];
  const transport = new Transport({ apiKey: 'key', modelId: 'model-a', endpoint: url,
    onError: (_error, context) => failures.push(context) });
  const started = performance.now();
  assert.equal(await transport.sendBatch([{}]), true);
  const elapsed = performance.now() - started;
  assert.equal(requests.length, 2);
  assert.ok(elapsed >= 950, `expected >=950ms, observed ${elapsed}ms`);
  assert.equal(requests[0].body.batchId, requests[1].body.batchId);
  assert.deepEqual(failures, []);
});

test('transport: 422 validation failure reports status without the response body', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 422, body: { detail: 'invalid event' } }));
  const failures = [];
  const messages = [];
  const originalError = console.error;
  console.error = message => messages.push(message);
  try {
    const transport = new Transport({ apiKey: 'key', modelId: 'model-a', endpoint: url,
      onError: (error, context) => failures.push({ status: error.response.status, context }) });
    assert.equal(await transport.sendBatch([{}]), false);
  } finally {
    console.error = originalError;
  }
  assert.equal(requests.length, 1);
  assert.equal(failures[0].status, 422);
  assert.equal(failures[0].context.type, 'validation');
  assert.match(messages[0], /HTTP 422/);
  assert.doesNotMatch(messages[0], /invalid event/);
});

for (const [label, status, code] of [
  ['server', 503, undefined],
  ['network', undefined, 'ECONNRESET'],
  ['timeout', undefined, 'ECONNABORTED'],
]) {
  test(`transport: ${label} errors and callback failures cannot leak nested credentials`, async () => {
    const fixture = 'sdk-fixture-credential';
    const raw = Object.assign(new Error(fixture), {
      code, config: { headers: { 'X-API-KEY': fixture } },
      request: { headers: { 'X-API-KEY': fixture } },
      response: status ? { status, data: { detail: fixture } } : undefined,
      cause: new Error(fixture),
    });
    const failures = [];
    const messages = [];
    const transport = new Transport({ apiKey: fixture, modelId: 'model-a', maxRetries: 0,
      onError: async (error, context) => {
        failures.push({ error, context });
        throw new Error(fixture);
      } });
    transport.api.post = async () => { throw raw; };
    const originalError = console.error;
    console.error = (...args) => messages.push(args.join(' '));
    try {
      assert.equal(await transport.sendBatch([{}]), false);
    } finally {
      console.error = originalError;
    }
    const [{ error, context }] = failures;
    assert.ok(error instanceof Error);
    assert.equal(context.type, 'network');
    assert.equal(error.response?.status, status);
    assert.equal(error.code, label === 'timeout' ? 'ETIMEDOUT' : undefined);
    assert.equal(error.cause, undefined);
    assert.equal(error.request, undefined);
    assert.equal(error.config, undefined);
    assert.doesNotMatch(JSON.stringify({ error, context }), new RegExp(fixture));
    assert.doesNotMatch(error.stack, new RegExp(fixture));
    assert.doesNotMatch(messages.join('\n'), new RegExp(fixture));
    assert.match(messages.at(-1), /callback failed/);
  });
}

test('transport: exhausted network retries make four attempts with 1s, 2s, 4s backoff', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 503, body: { message: 'unavailable' } }));
  const failures = [];
  const times = [];
  const transport = new Transport({ apiKey: 'key', modelId: 'model-a', endpoint: url,
    onError: (_error, context) => failures.push(context) });
  transport.api.interceptors.request.use(config => { times.push(performance.now()); return config; });
  assert.equal(await transport.sendBatch([{}]), false);
  assert.equal(times.length, 4);
  const delays = times.slice(1).map((time, i) => Math.round(time - times[i]));
  assert.ok(delays[0] >= 950 && delays[1] >= 1950 && delays[2] >= 3950, `observed delays: ${delays}`);
  assert.deepEqual(failures.map(f => f.type), ['network']);
  assert.equal(new Set(requests.map(r => r.body.batchId)).size, 1);
  assert.ok(requests.every(r => JSON.stringify(r.body) === JSON.stringify(requests[0].body)));
});

test('distinct logical batches keep distinct IDs even in one millisecond', async () => {
  const transport = new Transport({ apiKey: 'fixture', modelId: 'model-a' });
  const envelopes = [];
  transport.api.post = async (_, body) => { envelopes.push(body); return { status: 201 }; };
  const originalNow = Date.now;
  Date.now = () => 42;
  try {
    await Promise.all([transport.sendBatch([{}]), transport.sendBatch([{}])]);
  } finally {
    Date.now = originalNow;
  }
  assert.notEqual(envelopes[0].batchId, envelopes[1].batchId);
  assert.equal(typeof envelopes[0].batchId, 'string');
});

test('original singleton and multiple named instances keep separate model delivery', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 201, body: {} }));
  const clients = [guardrail, new Guardrail(), new Guardrail()];
  try {
    for (const [index, sdk] of clients.entries()) {
      sdk.init({ apiKey: `fixture-${index}`, modelId: `model-${index}`, endpoint: url });
      assert.equal(await sdk.wrap({ predict: async () => index }).predict({ x: index }), index);
    }
    assert.deepEqual(await Promise.all(clients.map(sdk => sdk.flush())), [true, true, true]);
    assert.deepEqual(requests.map(r => r.body.modelId).sort(), ['model-0', 'model-1', 'model-2']);
    for (const request of requests) {
      const index = Number(request.body.modelId.slice(-1));
      assert.equal(request.headers['x-api-key'], `fixture-${index}`);
      assert.equal(request.body.payload[0].prediction.value, index);
    }
  } finally {
    await Promise.all(clients.map(sdk => sdk.shutdown()));
  }
});

test('Guardrail wrap preserves results, model errors, and event schema', async () => {
  assert.ok(guardrail instanceof Guardrail);
  assert.equal(SDK_VERSION, packageJson.version);
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'key', modelId: 'model-a' });
  sdk.transport.api.post = async () => ({ status: 201 });
  const result = { label: 'approved', confidence: 0.8 };
  const modelError = new Error('model failure');
  const wrapped = sdk.wrap({ predict: async value => {
    if (value === 'error') throw modelError;
    return result;
  } });
  assert.strictEqual(await wrapped.predict({ amount: 2 }), result);
  await assert.rejects(wrapped.predict('error'), error => error === modelError);
  assert.equal(sdk.buffer.queue.length, 1);
  const event = sdk.buffer.queue[0];
  assert.deepEqual(Object.keys(event), [
    'eventId', 'modelId', 'timestamp', 'latencyMs', 'inputFeatures', 'prediction',
    'metadata', 'latency', 'input', 'output'
  ]);
  assert.deepEqual(Object.keys(event.prediction), ['value', 'label', 'confidence', 'type']);
  assert.deepEqual(Object.keys(event.metadata), [
    'method', 'domain', 'prediction_type', 'node_name', 'model_version'
  ]);
  await sdk.shutdown();
});

test('Guardrail reports adapter failures without changing model result', async () => {
  const failures = [];
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'key', modelId: 'model-a',
    inputAdapter: () => { throw new Error('adapter failure'); },
    onError: (error, context) => failures.push({ error, context }) });
  const result = { label: 'approved' };
  assert.strictEqual(await sdk.wrap({ predict: () => result }).predict({}), result);
  assert.equal(failures.length, 1);
  assert.equal(failures[0].error.message, 'adapter failure');
  assert.deepEqual(failures[0].context, { type: 'adapter', modelId: 'model-a' });
  assert.equal(sdk.buffer.queue.length, 0);
  await sdk.shutdown();
});

test('shutdown closes an empty buffer and preserves subsequent predictions and model errors', async () => {
  const failures = [];
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'fixture', modelId: 'closed-model',
    onError: (error, context) => {
      failures.push({ error, context });
      throw new Error('callback fixture');
    } });
  sdk.transport.api.post = async () => assert.fail('closed buffer sent telemetry');
  const modelError = new Error('application failure');
  const result = { value: 37 };
  const wrapped = sdk.wrap({ predict: input => {
    if (!input) throw modelError;
    return result;
  } });
  const shutdown = sdk.shutdown();
  assert.strictEqual(sdk.shutdown(), shutdown);
  assert.equal(await shutdown, true);
  assert.equal(sdk.buffer.timer, null);
  assert.strictEqual(await wrapped.predict({}), result);
  await assert.rejects(wrapped.predict(null), error => error === modelError);
  assert.deepEqual(sdk.buffer.queue, []);
  assert.equal(await sdk.flush(), true);
  assert.deepEqual(failures.map(({ context }) => context), [{ type: 'shutdown', modelId: 'closed-model' }]);
});

test('shutdown drains queued and in-flight telemetry and reports any failed delivery', async () => {
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'fixture', modelId: 'draining-model', batchSize: 2, maxRetries: 0 });
  const deliveries = [];
  let failInFlight;
  sdk.transport.api.post = async (_, body) => {
    deliveries.push(body.payload.map(event => event.prediction.value));
    if (deliveries.length === 1) {
      await new Promise((_, reject) => { failInFlight = reject; });
    }
    return { status: 201 };
  };
  const wrapped = sdk.wrap({ predict: value => value });
  await wrapped.predict(1);
  await wrapped.predict(2);
  await wrapped.predict(3);
  assert.deepEqual(deliveries, [[1, 2]]);
  const shutdown = sdk.shutdown();
  assert.equal(await wrapped.predict(4), 4);
  await new Promise(setImmediate);
  assert.deepEqual(deliveries, [[1, 2], [3]]);
  assert.equal(sdk.buffer.pending.size, 1);
  failInFlight(new Error('fixture network failure'));
  assert.equal(await shutdown, false);
  assert.equal(await sdk.shutdown(), false);
  assert.equal(sdk.buffer.pending.size, 0);
  assert.deepEqual(sdk.buffer.queue, []);
});

test('reinitialization keeps old deliveries separate and restores capture with an existing wrapper', async () => {
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'old-fixture', modelId: 'old-model' });
  const deliveries = [];
  let finishDelivery;
  sdk.transport.api.post = (_, body) => new Promise(resolve => {
    deliveries.push(body);
    finishDelivery = () => resolve({ status: 201 });
  });
  let finishPrediction;
  const wrapped = sdk.wrap({ predict: value => value ?? new Promise(resolve => { finishPrediction = resolve; }) });
  await wrapped.predict(1);
  const late = wrapped.predict();
  const oldShutdown = sdk.shutdown();
  sdk.init({ apiKey: 'new-fixture', modelId: 'new-model' });
  sdk.transport.api.post = async (_, body) => { deliveries.push(body); return { status: 201 }; };
  await wrapped.predict(2);
  finishPrediction(3);
  assert.equal(await late, 3);
  assert.equal(await sdk.flush(), true);
  finishDelivery();
  assert.equal(await oldShutdown, true);
  assert.equal(await sdk.shutdown(), true);
  assert.deepEqual(deliveries.map(body => [body.modelId, body.payload.map(row => row.prediction.value)]),
    [['old-model', [1]], ['new-model', [2]]]);
});

test('Guardrail init options reach transport and report auth failure', async t => {
  const { url, requests } = await endpoint(t, () => ({ status: 401, body: { message: 'Unauthorized' } }));
  const failures = [];
  const sdk = new Guardrail();
  sdk.init({ apiKey: 'wrong', modelId: 'model-a', endpoint: url,
    batchSize: 1, flushIntervalMs: 123, requestTimeoutMs: 42, maxQueueLimit: 2, maxRetries: 0,
    onError: (_error, context) => failures.push(context) });
  assert.equal(sdk.buffer.maxBatchSize, 1);
  assert.equal(sdk.buffer.flushInterval, 123);
  assert.equal(sdk.buffer.maxQueueLimit, 2);
  assert.equal(sdk.transport.api.defaults.timeout, 42);
  assert.equal(sdk.transport.maxRetries, 0);
  await sdk.wrap({ predict: value => value }).predict(1);
  await sdk.flush();
  assert.equal(requests.length, 1);
  assert.deepEqual(failures.map(f => f.type), ['auth']);
  assert.deepEqual(Object.keys(requests[0].body), [
    'batchId', 'modelId', 'sdkVersion', 'sentAt', 'metadata', 'payload'
  ]);
  await sdk.shutdown();
});

test('Guardrail init validates credentials and warns on unsupported predictionType', async () => {
  const sdk = new Guardrail();
  assert.throws(() => sdk.init({ apiKey: '', modelId: 'model-a' }), /apiKey/);
  assert.throws(() => sdk.init({ apiKey: 'key', modelId: ' ' }), /modelId/);
  const warnings = [];
  const originalWarn = console.warn;
  console.warn = message => warnings.push(message);
  try {
    sdk.init({ apiKey: 'key', modelId: 'model-a', predictionType: 'unknown' });
  } finally {
    console.warn = originalWarn;
  }
  assert.match(warnings[0], /Unsupported predictionType/);
  await sdk.shutdown();
});
