import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { buildSync } from 'esbuild';
import { formatVitalPercentage } from '../guardrail-dashboard/src/vitalDisplay.js';

for (const value of [null, undefined, NaN, Infinity, -Infinity]) {
  test(`unavailable ${String(value)} displays N/A, not fake health`, () => {
    assert.equal(formatVitalPercentage(value), 'N/A');
  });
}
for (const [value, expected] of [[0, '0.0%'], [0.5, '50.0%'], [1, '100.0%']]) {
  test(`genuine ${value} remains ${expected}`, () => {
    assert.equal(formatVitalPercentage(value), expected);
  });
}

// Render the real card with its existing React/styled-components dependencies.
// Bundle in memory: no browser, new framework or generated project files.
const dashboardDir = fileURLToPath(new URL('../guardrail-dashboard', import.meta.url));
const compiled = buildSync({
  stdin: { contents: `
    import React from 'react';
    import { renderToStaticMarkup } from 'react-dom/server';
    import Card from './src/AnimatedWaveCard.jsx';
    import { formatVitalPercentage } from './src/vitalDisplay.js';
    export const render = (value) => renderToStaticMarkup(React.createElement(Card, {
      title: 'Fairness', value: formatVitalPercentage(value), sub: 'Measured evidence only'
    }));`, resolveDir: dashboardDir },
  bundle: true, platform: 'node', format: 'cjs', write: false,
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
