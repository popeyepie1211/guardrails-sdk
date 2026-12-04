import { useEffect, useState } from 'react';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';
const loading = { data: null, error: null, loading: true };

export function useDashboardApi(path, interval = 3000) {
  const [result, setResult] = useState(null);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    let timer;
    async function refresh() {
      try {
        const response = await fetch(`${API_BASE_URL}${path}`, { signal: controller.signal });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        if (!controller.signal.aborted) setResult({ path, data, error: null });
      } catch (error) {
        if (!controller.signal.aborted) setResult({ path, data: null, error: error.message });
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(refresh, interval);
      }
    }
    void refresh();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [path, interval]);
  return path && result?.path === path ? result : loading;
}

export function formatObservationTime(time) {
  const date = new Date(Number.isFinite(time) ? time : Date.parse(time));
  return Number.isFinite(date.getTime()) ? date.toLocaleString() : 'N/A';
}

export function sdkExample(modelId, registration) {
  return `import { Guardrail } from 'guardrails-sdk';
import { predict } from './model.js'; // Your existing prediction function

const sdk = new Guardrail();
sdk.init({
  modelId: ${modelId ? JSON.stringify(modelId) : 'process.env.GUARDRAIL_MODEL_ID'},
  apiKey: process.env.GUARDRAIL_API_KEY,
  endpoint: process.env.GUARDRAIL_INGEST_URL,${registration?.domain ? `\n  domain: ${JSON.stringify(registration.domain)},` : ''}${registration?.prediction_type ? `\n  predictionType: ${JSON.stringify(registration.prediction_type)},` : ''}${registration?.version ? `\n  modelVersion: ${JSON.stringify(registration.version)},` : ''}
});

export const model = sdk.wrap({ predict });
// Call await model.predict(realFeatures) in your application.
export const shutdownMonitoring = () => sdk.shutdown();`;
}

export function vitalsHistory(rows, modelId) {
  const observations = new Map();
  for (const row of rows ?? []) {
    const time = Date.parse(row.time);
    if (row.model_id !== modelId || !Number.isFinite(time)) continue;
    const id = row.batch_id ?? row.time;
    const rawPsi = row.metrics?.psi?.value;
    const compatible = row.metrics?.psi?.semantics === 'psi_reference_histogram_tails_v2';
    observations.set(id, { id, time, compatible, psi: compatible && Number.isFinite(rawPsi) ? rawPsi : null });
  }
  return [...observations.values()].sort((a, b) => a.time - b.time);
}

export function graphSnapshot(vitals, governance) {
  if (governance?.wdag_status_json && Date.parse(governance.time) >= (Date.parse(vitals?.time) || 0)) {
    return { trace: governance.wdag_status_json, time: governance.time };
  }
  return { trace: vitals?.wdag_trace, time: vitals?.time };
}

export function graphElements(trace) {
  const records = Object.values(trace?.nodes ?? trace ?? {}).filter(node => typeof node?.name === 'string');
  const nodesByName = new Map(records.map(node => [node.name, node]));
  const nodes = [];
  const edges = [];
  const pending = new Set(nodesByName.keys());
  for (let column = 0; pending.size; column++) {
    const names = [...pending].filter(name => {
      const { upstream } = nodesByName.get(name);
      return !Array.isArray(upstream) || !upstream.some(parent => pending.has(parent));
    });
    if (!names.length) return { nodes: [], edges: [] };
    names.forEach((name, row) => {
      pending.delete(name);
      const data = nodesByName.get(name);
      nodes.push({ id: name, type: 'glass', position: { x: column * 315, y: row * 135 }, data });
      for (const target of Array.isArray(data.downstream) ? data.downstream : []) {
        if (!nodesByName.has(target)) continue;
        const weight = data.downstream_weights?.[target];
        edges.push({ id: JSON.stringify([name, target]), source: name, target,
          label: Number.isFinite(weight) ? String(weight) : undefined });
      }
    });
  }
  return { nodes, edges };
}

export function monitoringState(registration, latest, governance, trace, now = Date.now()) {
  const vitals = latest.data;
  const decision = governance.data;
  const lastSeen = Object.values(trace?.nodes ?? trace ?? {})
    .map(node => node?.heartbeat?.last_seen)
    .filter(time => Number.isFinite(Date.parse(time))).sort((a, b) => Date.parse(b) - Date.parse(a))[0];
  const time = lastSeen ?? vitals?.metrics?.last_measurement_time ?? vitals?.time;
  if (registration.error || latest.error || governance.error) return { label: 'Monitoring API unavailable', time };
  if (registration.loading || latest.loading || governance.loading) return { label: 'Loading monitoring status', time };
  const decisionIsLatest = Date.parse(decision?.time) >= (Date.parse(vitals?.time) || 0);
  if (decisionIsLatest && (decision.diagnosis === 'TELEMETRY_TIMEOUT' || decision.metrics_json?.evidence_freshness === 'historical')) {
    return { label: 'Telemetry timed out', time, historical: true };
  }
  if (registration.data?.registered && !registration.data.baseline_ready) return { label: 'Registered · baseline unavailable', time };
  if (registration.data?.registered && vitals?.status === 'no_data') return { label: 'Registered · waiting for first telemetry', time };
  if (!Number.isFinite(Date.parse(time))) return { label: 'Monitoring evidence unavailable', time };
  if (now - Date.parse(time) > 10 * 60 * 1000) return { label: 'Stale monitoring', time, historical: true };
  return { label: 'Actively monitored', time };
}
