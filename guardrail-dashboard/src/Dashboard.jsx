import React, { useEffect, useMemo, useRef, useState } from 'react';
import ReactFlow, { Background, Controls, MarkerType, Handle, Position } from 'reactflow';
import { BarChart, Bar, Cell, XAxis, YAxis, Tooltip, ResponsiveContainer, LineChart, Line, CartesianGrid } from 'recharts';
import { Shield, Activity, Users, Lock, Zap, Database, Cpu } from 'lucide-react';
import 'reactflow/dist/style.css';

import VitalCard from './AnimatedWaveCard';
import Panel from './PurpleFeatureCard';
import { formatVitalPercentage, securityCardDisplay } from './vitalDisplay';
import { formatObservationTime, graphElements, useDashboardApi, vitalsHistory } from './dashboardData';

const compactGraph = '(max-width: 899px)';
const graphStatuses = ['normal', 'warning', 'critical', 'locked', 'unavailable'];
const nodeStatus = status => status === 'green' ? 'normal'
  : status === 'grey' ? 'unavailable' : graphStatuses.includes(status) ? status : 'unknown';

const GraphNode = ({ data }) => {
  const status = nodeStatus(data.status);
  const direct = nodeStatus(data.direct_status);
  const inherited = nodeStatus(data.inherited_status);
  const Icon = data.name.includes('Data') ? Database : data.name.includes('Model') ? Shield : Cpu;

  return (
    <div className="console-node" data-tone={status}
      data-status={status} data-backend-status={data.status} data-direct-status={direct} data-inherited-status={inherited}>
      <Handle type="target" position={data.stacked ? Position.Top : Position.Left} />
      <Icon size={17} className="shrink-0 text-console-accent" aria-hidden="true" />
      <div>
        <div className="font-semibold text-white">{data.name.replace(/_/g, ' ')}</div>
        <span className="console-badge uppercase">{status}</span>
        <div className="text-console-muted text-[11px]">Direct {direct} · Inherited {inherited}</div>
        {data.heartbeat?.last_seen && (
          <div className="text-console-muted text-[11px]">
            Heartbeat {data.heartbeat.state === 'timed_out' ? 'timed out' : data.heartbeat.transition}
          </div>
        )}
      </div>
      <Handle type="source" position={data.stacked ? Position.Bottom : Position.Right} />
    </div>
  );
};

const nodeTypes = { glass: GraphNode };
const fitViewOptions = { padding: .18, maxZoom: 1 };
const edgeOptions = {
  markerEnd: { type: MarkerType.ArrowClosed, color: '#00e5cc' },
  style: { stroke: 'var(--accent)', strokeWidth: 1.5 },
  labelStyle: { fill: 'var(--text)', fontSize: 12 },
  labelBgStyle: { fill: 'var(--surface)' },
};
const tooltipStyle = { backgroundColor: 'var(--control)', border: '1px solid var(--line)', borderRadius: 4, color: 'var(--text)' };
const attributionColors = ['var(--blue)', 'var(--accent)', 'var(--violet)', 'var(--warning)', 'var(--success)'];

export default function ExecutiveDashboard({ model, registration, latest, governance, graph, monitoring }) {
  const modelId = model.model_id;
  const historyResult = useDashboardApi(`/api/vitals/history?model_id=${encodeURIComponent(modelId)}`);
  const history = vitalsHistory(Array.isArray(historyResult.data) ? historyResult.data : [], modelId);
  const hasPsi = history.some(point => point.psi !== null);
  const metrics = latest.data?.model_id === modelId ? latest.data : null;
  const decision = governance.data?.model_id === modelId ? governance.data : null;
  const [stacked, setStacked] = useState(() => window.matchMedia(compactGraph).matches);
  const graphRegion = useRef(null);
  const [flow, setFlow] = useState(null);

  useEffect(() => {
    const query = window.matchMedia(compactGraph);
    const update = () => setStacked(query.matches);
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);

  const { nodes, edges } = useMemo(() => {
    const elements = graphElements(graph.trace);
    if (stacked) elements.nodes = elements.nodes.map(node => ({
      ...node,
      position: { x: node.position.y * 2, y: node.position.x * .43 },
      data: { ...node.data, stacked },
    }));
    return elements;
  }, [graph.trace, stacked]);
  const topologyKey = JSON.stringify([stacked, nodes.map(node => node.id), edges.map(edge => edge.id)]);

  useEffect(() => {
    if (!flow || !graphRegion.current) return;
    const observer = new ResizeObserver(() => flow.fitView(fitViewOptions));
    observer.observe(graphRegion.current);
    return () => observer.disconnect();
  }, [flow, topologyKey]);

  const shapStatus = metrics?.metrics?.shap_status;
  const shap = shapStatus?.available === true
    ? Object.entries(metrics?.metrics?.shap_feature_importance ?? {})
      .filter(([, weight]) => Number.isFinite(weight))
      .map(([name, weight]) => ({ name, weight }))
      .sort((a, b) => b.weight - a.weight).slice(0, 8)
    : [];
  const activityTone = latest.error || governance.error ? 'critical'
    : monitoring.historical ? 'warning' : monitoring.label === 'Actively monitored' ? 'accent' : 'unavailable';

  return (
    <main className="console-page space-y-4">
      <header className="console-context">
        <div className="min-w-0">
          <h1 className="console-page-title">{model.model_name || modelId}</h1>
          <div className="console-meta">
            <span>Model <strong>{modelId}</strong></span>
            <span>Version <strong>{registration?.version ?? 'N/A'}</strong></span>
            <span>Domain <strong>{registration?.domain ?? 'N/A'}</strong></span>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <span role="status" className="console-badge" data-tone={activityTone}>
            <Activity size={12} aria-hidden="true" />{monitoring.label}
          </span>
          {metrics?.time && <span className="console-meta">Last measurement <time dateTime={metrics.time}>{formatObservationTime(metrics.time)}</time></span>}
        </div>
      </header>

      {latest.error && <p role="alert" className="text-console-critical">Vitals refresh failed ({latest.error}).</p>}
      {monitoring.historical && <p className="text-console-muted">The measurements below are historical.</p>}
      {metrics?.time && !['vitals_v2', 'vitals_v3'].includes(metrics.metrics?.measurement_semantics) &&
        <p className="text-console-muted">Saved vital scores use an unverified measurement version.</p>}
      {metrics?.time && metrics.metrics?.measurement_semantics === 'vitals_v2' &&
        <p className="text-console-muted">Saved stability uses earlier PSI semantics.</p>}
      {metrics?.metrics?.evaluation_complete === false && <p className="text-console-muted">Some vitals have unavailable evidence.</p>}

      <section className="console-vitals" aria-label="Five Vitals">
        <VitalCard title="Fairness" value={formatVitalPercentage(metrics?.fairness)} icon={<Users size={52} />}
          sub={metrics?.metrics?.statistical_parity?.reason || '1 − absolute SPD'} />
        <VitalCard title="Stability" value={formatVitalPercentage(metrics?.stability)} icon={<Activity size={52} />}
          tone="violet" sub="max(0, 1 − PSI)" />
        <VitalCard title="Security" icon={<Shield size={52} />} {...securityCardDisplay(metrics)} />
        <VitalCard title="Privacy" value={formatVitalPercentage(metrics?.privacy)} icon={<Lock size={52} />}
          tone="blue" sub={metrics?.metrics?.privacy_score?.reason || 'Non-unique record share'} />
        <VitalCard title="Transparency" value={formatVitalPercentage(metrics?.transparency)} icon={<Zap size={52} />}
          tone="violet" sub="Normalized SHAP attribution spread" />
      </section>

      <div className="console-monitoring">
        <Panel title="WDAG Integrity Map" description="Directed dependencies and evaluated node status.">
          {(governance.error || latest.error) && <p role="alert" className="text-console-critical text-sm">Graph refresh failed. Any graph shown is from the last available record.</p>}
          {nodes.length > 0 ? (
            <>
              <p className="console-meta mb-2">Graph recorded <time dateTime={graph.time}>{formatObservationTime(graph.time)}</time></p>
              <div ref={graphRegion} className="console-graph" role="region" aria-label="WDAG graph">
                <ReactFlow key={topologyKey} nodes={nodes} edges={edges} nodeTypes={nodeTypes} defaultEdgeOptions={edgeOptions}
                  fitView fitViewOptions={fitViewOptions} onInit={setFlow} minZoom={0.15} nodesDraggable={false} nodesConnectable={false}>
                  <Background color="#222" gap={19} size={1} />
                  <Controls showInteractive={false} />
                </ReactFlow>
              </div>
            </>
          ) : <p className="text-sm text-console-muted">
            {latest.loading || governance.loading ? 'Loading WDAG graph…' : 'WDAG topology unavailable for this model.'}
          </p>}
        </Panel>

        <Panel title="Remediation Funnel" description="Digital Judge recommendations and telemetry activity.">
          <div className="console-rows">
            {decision ? (
              <AlertItem title={decision.diagnosis?.replaceAll('_', ' ') ?? 'Diagnosis unavailable'}
                status={decision.severity ?? 'Unavailable'} tone={decision.severity?.toLowerCase() ?? 'unavailable'}
                desc={decision.recommended_action?.replaceAll('_', ' ') ?? 'Recommendation unavailable'} />
            ) : <p className="text-sm text-console-muted">{governance.error ? 'Governance API unavailable' : 'No decision available'}</p>}
            <AlertItem title="Last evaluated telemetry" status={formatObservationTime(monitoring.time)}
              tone="accent" desc={monitoring.historical ? 'Historical evidence' : monitoring.label} />
            <AlertItem title="Inference latency" status="N/A" desc="The monitoring API does not expose an inference latency measurement." />
          </div>
        </Panel>
      </div>

      <div className="console-charts">
        <Panel title="Transparency Heatmap" description="Mean absolute SHAP attribution by feature for the last measured batch.">
          {shap.length === 0 ? <p className="text-xs text-console-muted">
            {latest.loading ? 'Loading SHAP evidence…' : `SHAP unavailable${shapStatus?.reason ? ` (${shapStatus.reason})` : ''}`}
          </p> : <div className="h-56 min-w-0">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart layout="vertical" data={shap}>
                <XAxis type="number" tick={{ fill: 'var(--muted)', fontSize: 11 }} axisLine={false} tickLine={false} />
                <YAxis dataKey="name" type="category" stroke="var(--muted)" fontSize={11} width={104} axisLine={false} tickLine={false} />
                <Tooltip cursor={{ fill: '#00e5cc0f' }} contentStyle={tooltipStyle} />
                <Bar dataKey="weight" radius={[0, 2, 2, 0]} barSize={13}>
                  {shap.map(({ name }, i) => <Cell key={name} fill={attributionColors[i % attributionColors.length]} />)}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          </div>}
        </Panel>

        <Panel title="Drift Time-Series" description="Raw Population Stability Index from persisted observations (last 24 hours).">
          {history.some(point => !point.compatible) && <p className="text-xs text-console-muted">Older records with unverified PSI semantics are shown as gaps.</p>}
          {hasPsi ? <div className="h-56 min-w-0" data-observations={history.length}>
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={history}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--line)" vertical={false} />
                <XAxis dataKey="time" type="number" domain={['dataMin', 'dataMax']} tickFormatter={formatObservationTime}
                  stroke="var(--muted)" fontSize={10} axisLine={false} tickLine={false} />
                <YAxis stroke="var(--muted)" fontSize={11} axisLine={false} tickLine={false} width={35} domain={['auto', 'auto']} />
                <Tooltip labelFormatter={formatObservationTime} contentStyle={tooltipStyle} itemStyle={{ color: 'var(--accent)' }} />
                <Line type="linear" dataKey="psi" name="Raw PSI" connectNulls={false}
                  stroke="var(--accent)" strokeWidth={2} dot={{ r: 3, fill: 'var(--surface)', stroke: 'var(--accent)' }}
                  isAnimationActive={false} />
              </LineChart>
            </ResponsiveContainer>
          </div> : <p className="text-xs text-console-muted">
            {historyResult.error ? `History refresh failed (${historyResult.error}).`
              : historyResult.loading ? 'Loading history…' : 'No compatible PSI observations in this window.'}
          </p>}
        </Panel>
      </div>
    </main>
  );
}

const AlertItem = ({ title, status, tone = 'unavailable', desc }) => (
  <div>
    <span className="console-badge" data-tone={tone}>{status}</span>
    <h3 className="mt-1 text-sm font-semibold text-white">{title}</h3>
    <p className="text-xs text-console-muted">{desc}</p>
  </div>
);
