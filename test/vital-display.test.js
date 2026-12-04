import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { buildSync } from 'esbuild';
import { formatVitalPercentage, securityCardDisplay } from '../guardrail-dashboard/src/vitalDisplay.js';

for (const value of [null, undefined, NaN, Infinity, -Infinity, -0.2, 1.2, '0.7']) {
  test(`unavailable ${String(value)} displays N/A, not fake health`, () => {
    assert.equal(formatVitalPercentage(value), 'N/A');
  });
}
for (const [value, expected] of [[0, '0.0%'], [0.5, '50.0%'], [1, '100.0%']]) {
  test(`genuine ${value} remains ${expected}`, () => {
    assert.equal(formatVitalPercentage(value), expected);
  });
}

test('Security uses OOD status even when the overall batch is critical', () => {
  const card = securityCardDisplay({ status: 'critical', security: 1, metrics: {
    ood_score: { status: 'normal', value: 0 },
    linf: { status: 'normal', value: 1.55 },
  } });
  assert.equal(card.value, '100.0%');
  assert.match(card.sub, /OOD normal/);
  assert.equal(card.tone, 'normal');
});

test('Security labels elevated L-infinity separately and highlights measured OOD risk', () => {
  const vitals = { security: 0.8, metrics: {
    ood_score: { status: 'normal', value: 0.2 },
    linf: { status: 'critical', value: 4 },
  } };
  assert.match(securityCardDisplay(vitals).sub, /OOD normal · L∞ critical/);
  assert.equal(securityCardDisplay(vitals).tone, 'normal');
  vitals.metrics.ood_score.status = 'warning';
  assert.equal(securityCardDisplay(vitals).tone, 'warning');
  vitals.metrics.ood_score.status = 'critical';
  assert.equal(securityCardDisplay(vitals).tone, 'critical');
  vitals.metrics.ood_score.availability = 'INSUFFICIENT_EVIDENCE';
  vitals.security = null;
  const unavailable = securityCardDisplay(vitals);
  assert.equal(unavailable.value, 'N/A');
  assert.equal(unavailable.tone, 'unavailable');
  assert.match(unavailable.sub, /OOD status unavailable · L∞ critical/);
});

// Render the real card with its existing React/styled-components dependencies.
// Bundle in memory: no browser, new framework or generated project files.
const dashboardDir = fileURLToPath(new URL('../guardrail-dashboard', import.meta.url));
const compiled = buildSync({
  stdin: { contents: `
    import React from 'react';
    import { renderToStaticMarkup } from 'react-dom/server';
    import Card from './src/AnimatedWaveCard.jsx';
    export { formatObservationTime, graphElements, graphSnapshot, monitoringState, sdkExample, vitalsHistory } from './src/dashboardData.js';
    import { formatVitalPercentage } from './src/vitalDisplay.js';
    export const render = (value) => renderToStaticMarkup(React.createElement(Card, {
      title: 'Fairness', value: formatVitalPercentage(value), sub: 'Measured evidence only'
    }));`, resolveDir: dashboardDir },
  bundle: true, platform: 'node', format: 'cjs', write: false,
  define: { 'import.meta.env.VITE_API_URL': '""' },
  mainFields: ['module', 'main'], // Match the dashboard's ESM dependency entry points.
});
const renderedModule = { exports: {} };
new Function('require', 'module', 'exports', compiled.outputFiles[0].text)(
  createRequire(new URL('../guardrail-dashboard/package.json', import.meta.url)),
  renderedModule, renderedModule.exports,
);
test('real card renders missing evidence as N/A, not 0%', () => {
  const html = renderedModule.exports.render(null);
  assert.match(html, /class="value">N\/A<\/div>/);
  assert.doesNotMatch(html, /class="value">0\.0%<\/div>/);
});
test('real card preserves genuine zero and numeric percentage', () => {
  assert.match(renderedModule.exports.render(0), /class="value">0\.0%<\/div>/);
  assert.match(renderedModule.exports.render(0.85), /class="value">85\.0%<\/div>/);
});

const { formatObservationTime, graphElements, graphSnapshot, monitoringState, vitalsHistory, sdkExample } = renderedModule.exports;

test('PSI history uses persisted batch identity and time and preserves zero and legacy gaps', () => {
  const row = (batch_id, time, value, measurement_semantics = 'vitals_v3') =>
    ({ batch_id, model_id: 'a', time, stability: 1, metrics: {
      psi: { value, semantics: measurement_semantics === 'vitals_v3' ? 'psi_reference_histogram_tails_v2' : undefined },
      measurement_semantics,
    } });
  const early = row('first', '2026-12-03T08:00:00Z', 0);
  const late = row('last', '2026-12-03T08:37:00Z', 2);
  const legacy = row(null, '2026-12-03T08:07:00Z', 1, 'legacy');
  const earlierPsi = row('previous-psi', '2026-12-03T08:18:00Z', 0.5, 'vitals_v2');
  const other = { ...early, model_id: 'b' };
  assert.deepEqual(vitalsHistory([late, early, other, legacy, earlierPsi, early], 'a').map(({ id, time, psi }) => [id, time, psi]), [
    ['first', Date.parse(early.time), 0], [legacy.time, Date.parse(legacy.time), null],
    ['previous-psi', Date.parse(earlierPsi.time), null], ['last', Date.parse(late.time), 2],
  ]);
  assert.deepEqual(vitalsHistory([], 'a'), []);
  assert.equal(formatObservationTime(Date.parse(early.time)), new Date(early.time).toLocaleString());
  assert.equal(formatObservationTime(null), 'N/A');
});

test('graph uses persisted statuses and directed weighted edges for non-default topology', () => {
  const parent = { name: 'root', downstream: ['child'], downstream_weights: { child: 0.6 }, status: 'warning' };
  const child = { name: 'child', upstream: ['root'], status: 'critical', direct_status: 'critical', inherited_status: 'warning' };
  const { nodes, edges } = graphElements({ nodes: { child, root: parent } });
  assert.deepEqual(nodes.map(node => [node.id, node.data.status]), [['root', 'warning'], ['child', 'critical']]);
  assert.ok(nodes[0].position.x < nodes[1].position.x);
  assert.deepEqual(edges.map(edge => [edge.source, edge.target, edge.label]), [['root', 'child', '0.6']]);
  assert.equal(nodes[1].data.direct_status, 'critical');
  assert.deepEqual(graphElements(null), { nodes: [], edges: [] });
});

test('more recent timeout graph wins while registration, stale observations and errors stay distinct', () => {
  const time = '2026-12-03T08:00:00Z';
  const vitals = { time, wdag_trace: { observed: { status: 'green' } } };
  const timeout = { diagnosis: 'TELEMETRY_TIMEOUT', time: '2026-12-03T08:11:00Z', wdag_status_json: { observed: { status: 'grey' } } };
  const registration = { data: { registered: true, baseline_ready: true } };
  const latest = { data: vitals };
  assert.equal(graphSnapshot(vitals, timeout).trace.observed.status, 'grey');
  assert.equal(monitoringState(registration, latest, { data: timeout }, {}).label, 'Telemetry timed out');
  assert.equal(monitoringState(registration, latest, {}, {}, Date.parse(timeout.time)).label, 'Stale monitoring');
  assert.match(monitoringState(registration, { data: { status: 'no_data' } }, {}, {}).label, /waiting/);
  assert.match(monitoringState(registration, { error: 'HTTP 500' }, {}, {}).label, /API unavailable/);
});

test('SDK example binds the selected registration with process-only credential references', () => {
  const example = sdkExample('fixture', { domain: 'standard', prediction_type: 'regression', version: 'v2' });
  assert.match(example, /modelId: "fixture"/);
  assert.match(example, /predictionType: "regression"/);
  assert.match(example, /modelVersion: "v2"/);
  assert.match(example, /apiKey: process\.env\.GUARDRAIL_API_KEY/);
  assert.match(example, /sdk\.wrap\(\{ predict \}\)/);
});
