import React, { useMemo } from 'react';
import { motion as Motion } from 'framer-motion';
import ReactFlow, { Background as FlowBackground, Controls, MarkerType, Handle, Position } from 'reactflow';
import {
  BarChart, Bar, Cell, XAxis, YAxis, Tooltip, ResponsiveContainer,
  LineChart, Line, CartesianGrid
} from 'recharts';
import { Shield, Activity, Users, Lock, Zap, Database, Cpu } from 'lucide-react';
import 'reactflow/dist/style.css';

import AnimatedWaveCard from './AnimatedWaveCard';
import CyberBackground from './CyberBackground';
import PurpleFeatureCard from './PurpleFeatureCard';
import { formatVitalPercentage, securityCardDisplay } from './vitalDisplay';

import { formatObservationTime, graphElements, useDashboardApi, vitalsHistory } from './dashboardData';

// --- NEW LOCAL COMPONENT: TypewriterEffect ---
const TypewriterEffect = ({ text }) => {
  const characters = text.split("");

  const containerVariants = {
    hidden: { opacity: 1 },
    visible: { opacity: 1, transition: { staggerChildren: 0.08 } },
  };

  const childVariants = {
    hidden: { opacity: 0, x: -5 },
    visible: { opacity: 1, x: 0 },
  };

  return (
    <div className="flex items-center">
      <Motion.h1
        variants={containerVariants}
        initial="hidden"
        animate="visible"
        className="text-3xl sm:text-6xl font-black tracking-tighter text-transparent bg-clip-text bg-gradient-to-r from-white via-orange-100 to-orange-300 cursor-default"
      >
        {characters.map((char, index) => (
          <Motion.span key={index} variants={childVariants}>{char}</Motion.span>
        ))}
      </Motion.h1>
      <Motion.span
        animate={{ opacity: [0, 1, 0] }}
        transition={{ duration: 0.8, repeat: Infinity, ease: "linear" }}
        className="ml-2 inline-block w-1.5 h-12 bg-orange-500 shadow-[0_0_15px_#f97316] rounded-full"
      />
    </div>
  );
};

// --- ANIMATION VARIANTS ---
const containerVariants = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.1 } }
};

const itemVariants = {
  hidden: { opacity: 0, y: 20 },
  show: { opacity: 1, y: 0, transition: { type: "spring", stiffness: 300, damping: 24 } }
};


const colors = {
  normal: 'border-emerald-500/60 bg-emerald-950/70',
  warning: 'border-amber-500/60 bg-amber-950/70',
  critical: 'border-red-500/60 bg-red-950/70',
  locked: 'border-red-500/60 bg-red-950/70',
  unavailable: 'border-slate-500/60 bg-black/70',
  unknown: 'border-slate-500/60 bg-black/70',
};
const nodeStatus = status => status === 'green' ? 'normal'
  : status === 'grey' ? 'unavailable' : Object.hasOwn(colors, status) ? status : 'unknown';

const GlassNode = ({ data }) => {
  const status = nodeStatus(data.status);
  const direct = nodeStatus(data.direct_status);
  const inherited = nodeStatus(data.inherited_status);
  const Icon = data.name.includes('Data') ? Database : data.name.includes('Model') ? Shield : Cpu;
  return (
    <div data-status={status} data-backend-status={data.status} data-direct-status={direct} data-inherited-status={inherited}
      className={`relative w-60 min-h-24 px-4 py-3 rounded-xl border shadow-2xl flex items-center gap-3 ${colors[status]}`}>
      <Handle type="target" position={Position.Left} className="w-2 h-2 bg-orange-500 border-none" />
      <Icon size={18} className="shrink-0 text-orange-300" />
      <div>
        <div className="text-sm font-black text-white">{data.name.replace(/_/g, ' ')}</div>
        <div className="text-xs uppercase tracking-wide text-white">{status}</div>
        <div className="text-[10px] text-orange-100/80">Direct {direct} · Inherited {inherited}</div>
        {data.heartbeat?.last_seen && <div className="text-[10px] text-orange-100/80">Heartbeat {data.heartbeat.state === 'timed_out' ? 'timed out' : data.heartbeat.transition}</div>}
      </div>
      <Handle type="source" position={Position.Right} className="w-2 h-2 bg-orange-500 border-none" />
    </div>
  );
};

const nodeTypes = { glass: GlassNode };
const edgeOptions = {
  markerEnd: { type: MarkerType.ArrowClosed, color: '#f97316' },
  style: { stroke: '#f97316', strokeWidth: 2 },
  labelStyle: { fill: '#fed7aa' },
  labelBgStyle: { fill: '#1a0b06' },
};

export default function ExecutiveDashboard({ modelId, latest, governance, graph, monitoring }) {
  const historyResult = useDashboardApi(`/api/vitals/history?model_id=${encodeURIComponent(modelId)}`);
  const history = vitalsHistory(Array.isArray(historyResult.data) ? historyResult.data : [], modelId);
  const hasPsi = history.some(point => point.psi !== null);
  const metrics = latest.data?.model_id === modelId ? latest.data : null;
  const decision = governance.data?.model_id === modelId ? governance.data : null;
  const { nodes, edges } = useMemo(() => graphElements(graph.trace), [graph.trace]);
  const topologyKey = JSON.stringify([nodes.map(node => node.id), edges.map(edge => edge.id)]);
  const shapStatus = metrics?.metrics?.shap_status;
  const shap = shapStatus?.available === true
    ? Object.entries(metrics?.metrics?.shap_feature_importance ?? {})
      .filter(([, weight]) => Number.isFinite(weight))
      .map(([name, weight]) => ({ name, weight }))
      .sort((a, b) => b.weight - a.weight).slice(0, 8)
    : [];

  return (
    <div className="min-h-screen text-slate-200 font-sans selection:bg-orange-500/30 overflow-x-hidden relative bg-[#070707]">
      <CyberBackground />
      <div className="absolute top-[-20%] left-[20%] w-[650px] h-[500px] bg-orange-600/20 rounded-full blur-[150px] pointer-events-none z-[1]" />
      <div className="absolute top-[-18%] right-[-8%] w-[520px] h-[420px] bg-red-600/15 rounded-full blur-[130px] pointer-events-none z-[1]" />
      <div className="absolute bottom-[-20%] left-[-10%] w-[520px] h-[420px] bg-orange-500/10 rounded-full blur-[130px] pointer-events-none z-[1]" />

      <div className="relative z-10 p-8 min-h-screen w-full">
        <Motion.header
          initial={{ opacity: 0, y: -30 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.8 }}
          className="flex flex-wrap gap-4 justify-between items-end mb-12 border-b border-orange-500/20 pb-8"
        >
          <div>
            <div className="flex items-center gap-4 mb-2">
              <Motion.div whileHover={{ rotate: 15 }} className="bg-gradient-to-br from-[#431407] to-[#c2410c] p-3 rounded-xl shadow-[0_0_25px_rgba(249,115,22,0.35)] border border-orange-500/25">
                <Shield size={32} className="text-white" />
              </Motion.div>
              <TypewriterEffect text="GuardRails.AI" />
            </div>
            {metrics?.time && <p className="text-orange-200/70 text-xs ml-1">Last measurement <time dateTime={metrics.time}>{formatObservationTime(metrics.time)}</time></p>}
          </div>
          <div role="status" className="bg-black/45 backdrop-blur-md border border-orange-500/35 px-6 py-2.5 rounded-full flex items-center gap-3">
            <Activity size={14} className="text-orange-400" />
            <span className="text-[11px] font-black uppercase tracking-wider text-orange-200">{monitoring.label}</span>
          </div>
        </Motion.header>

        {latest.error && <p role="alert" className="mb-4 text-red-300">Vitals refresh failed ({latest.error}).</p>}
        {monitoring.historical && <p className="mb-4 text-orange-300">The measurements below are historical.</p>}
        {metrics?.time && metrics.metrics?.measurement_semantics !== 'vitals_v2' &&
          <p className="mb-4 text-orange-200/70">Saved vital scores use an unverified measurement version.</p>}
        {metrics?.metrics?.evaluation_complete === false && <p className="mb-4 text-orange-200/70">Some vitals have unavailable evidence.</p>}
        <Motion.div variants={containerVariants} initial="hidden" animate="show" className="grid grid-cols-1 md:grid-cols-5 gap-6 mb-12">
          <Motion.div variants={itemVariants} whileHover={{ y: -5 }} className="h-full">
            <AnimatedWaveCard title="Fairness" value={formatVitalPercentage(metrics?.fairness)} icon={<Users size={32} />} sub={metrics?.metrics?.statistical_parity?.reason || '1 − absolute SPD'} gradientColor="linear-gradient(744deg,#a855f7,#7e22ce 60%,#d8b4fe)" />
          </Motion.div>
          <Motion.div variants={itemVariants} whileHover={{ y: -5 }} className="h-full">
            <AnimatedWaveCard title="Stability" value={formatVitalPercentage(metrics?.stability)} icon={<Activity size={32} />} sub="max(0, 1 − PSI)" gradientColor="linear-gradient(744deg,#10b981,#047857 60%,#34d399)" />
          </Motion.div>
          <Motion.div variants={itemVariants} whileHover={{ y: -5 }} className="h-full">
            <AnimatedWaveCard title="Security" icon={<Shield size={32} />} {...securityCardDisplay(metrics)} />
          </Motion.div>
          <Motion.div variants={itemVariants} whileHover={{ y: -5 }} className="h-full">
            <AnimatedWaveCard title="Privacy" value={formatVitalPercentage(metrics?.privacy)} icon={<Lock size={32} />} sub={metrics?.metrics?.privacy_score?.reason || 'Non-unique record share'} gradientColor="linear-gradient(744deg,#c084fc,#9333ea 60%,#e9d5ff)" />
          </Motion.div>
          <Motion.div variants={itemVariants} whileHover={{ y: -5 }} className="h-full">
            <AnimatedWaveCard title="Transparency" value={formatVitalPercentage(metrics?.transparency)} icon={<Zap size={32} />} sub="Normalized SHAP attribution spread" gradientColor="linear-gradient(744deg,#f59e0b,#b45309 60%,#fbbf24)" />
          </Motion.div>
        </Motion.div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-8">
          <Motion.div initial={{ opacity: 0, scale: 0.95 }} animate={{ opacity: 1, scale: 1 }} transition={{ duration: 0.6, delay: 0.3 }} className="min-w-0 lg:col-span-2">
            <PurpleFeatureCard title="WDAG Integrity Map" description="Directed dependencies and evaluated node status." className="border-orange-500/40 bg-gradient-to-br from-[#1a0b06]/95 to-[#0a0a0a]/75">
              {(governance.error || latest.error) && <p role="alert" className="text-red-300 text-sm">Graph refresh failed. Any graph shown is from the last available record.</p>}
              {nodes.length > 0 ? (
                <>
                  <p className="text-xs text-orange-100/70 mb-2">Graph recorded <time dateTime={graph.time}>{formatObservationTime(graph.time)}</time></p>
                  <div className="h-[350px] w-full bg-black/35 rounded-xl overflow-hidden border border-orange-500/25 mt-2" aria-label="WDAG graph">
                    <ReactFlow key={topologyKey} nodes={nodes} edges={edges} nodeTypes={nodeTypes} defaultEdgeOptions={edgeOptions}
                      fitView minZoom={0.15} nodesDraggable={false} nodesConnectable={false} className="bg-transparent">
                      <FlowBackground color="#fb923c" gap={20} size={1} className="opacity-10" />
                      <Controls showInteractive={false} className="bg-[#1b0f0a] border-orange-500/35 fill-orange-300 shadow-xl" />
                    </ReactFlow>
                  </div>
                </>
              ) : <p className="text-sm text-orange-100/70">
                {latest.loading || governance.loading ? 'Loading WDAG graph…' : 'WDAG topology unavailable for this model.'}
              </p>}
            </PurpleFeatureCard>
          </Motion.div>

          <Motion.div initial={{ opacity: 0, x: 20 }} animate={{ opacity: 1, x: 0 }} transition={{ duration: 0.6, delay: 0.4 }}>
            <PurpleFeatureCard title="Remediation Funnel" description="Digital Judge recommendations and telemetry activity." className="border-orange-500/40 bg-gradient-to-br from-[#1a0b06]/95 to-[#0a0a0a]/75">
              <div className="space-y-4 mt-2">
                {decision ? (
                  <AlertItem title={decision.diagnosis?.replaceAll('_', ' ') ?? 'Diagnosis unavailable'}
                    status={decision.severity ?? 'Unavailable'} color={['CRITICAL', 'HIGH'].includes(decision.severity) ? 'red' : 'purple'}
                    desc={decision.recommended_action?.replaceAll('_', ' ') ?? 'Recommendation unavailable'} />
                ) : <p className="text-sm text-orange-100/70">{governance.error ? 'Governance API unavailable' : 'No decision available'}</p>}
                <AlertItem title="Last evaluated telemetry" status={monitoring.time ? formatObservationTime(monitoring.time) : 'N/A'}
                  color="purple" desc={monitoring.historical ? 'Historical evidence' : monitoring.label} />
                <AlertItem title="Inference latency" status="N/A" color="purple" desc="The monitoring API does not expose an inference latency measurement." />
              </div>
            </PurpleFeatureCard>
          </Motion.div>
        </div>

        <Motion.div variants={containerVariants} initial="hidden" whileInView="show" viewport={{ once: true }} className="grid grid-cols-1 lg:grid-cols-2 gap-8 mt-8">
           <Motion.div variants={itemVariants}>
              <PurpleFeatureCard title="Transparency Heatmap" description="Mean absolute SHAP attribution by feature for the last measured batch." className="border-orange-500/40 bg-gradient-to-br from-[#1a0b06]/95 to-[#0a0a0a]/75">
                {shap.length === 0 ? <p className="text-xs text-orange-300/80">
                  {latest.loading ? 'Loading SHAP evidence…' : `SHAP unavailable${shapStatus?.reason ? ` (${shapStatus.reason})` : ''}`}
                </p> : <div className="h-56 mt-4">
                   <ResponsiveContainer width="100%" height="100%">
                      <BarChart layout="vertical" data={shap}>
                         <XAxis type="number" hide />
                         <YAxis dataKey="name" type="category" stroke="#fed7aa" fontSize={12} width={120} axisLine={false} tickLine={false} />
                         <Tooltip cursor={{ fill: 'rgba(249, 115, 22, 0.15)' }} contentStyle={{backgroundColor: 'rgba(9, 9, 11, 0.95)', border: '1px solid rgba(249,115,22,0.4)', borderRadius: '12px', color: '#fff'}} />
                         <Bar dataKey="weight" radius={[0, 8, 8, 0]} barSize={24}>
                            {shap.map(({ name }, i) => (
                              <Cell key={name} fill={i === 0 ? '#fb923c' : 'rgba(234, 88, 12, 0.4)'} className="transition-all duration-300 hover:opacity-80" />
                            ))}
                         </Bar>
                      </BarChart>
                   </ResponsiveContainer>
                </div>}
              </PurpleFeatureCard>
           </Motion.div>

           <Motion.div variants={itemVariants}>
              <PurpleFeatureCard title="Drift Time-Series" description="Raw Population Stability Index from persisted observations (last 24 hours)." className="border-orange-500/40 bg-gradient-to-br from-[#1a0b06]/95 to-[#0a0a0a]/75">
                {history.some(point => !point.compatible) && <p className="text-xs text-orange-300/80">Older records with unverified PSI semantics are shown as gaps.</p>}
                {hasPsi ? <div className="h-56 mt-4" data-observations={history.length}>
                  <ResponsiveContainer width="100%" height="100%">
                    <LineChart data={history}>
                      <CartesianGrid strokeDasharray="3 3" stroke="rgba(249, 115, 22, 0.1)" vertical={false} />
                      <XAxis dataKey="time" type="number" domain={['dataMin', 'dataMax']} tickFormatter={formatObservationTime} stroke="#fed7aa" fontSize={10} axisLine={false} tickLine={false} />
                      <YAxis stroke="#fed7aa" fontSize={10} axisLine={false} tickLine={false} width={40} domain={['auto', 'auto']} />
                      <Tooltip labelFormatter={formatObservationTime}
                        contentStyle={{backgroundColor: 'rgba(9, 9, 11, 0.95)', border: '1px solid rgba(249,115,22,0.4)', borderRadius: '12px', color: '#fff'}}
                        itemStyle={{ color: '#fb923c' }}
                      />
                      <Line
                        type="linear"
                        dataKey="psi" name="Raw PSI" connectNulls={false}
                        stroke="#fb923c"
                        strokeWidth={3}
                        dot={{ r: 4, fill: '#0a0a0a', stroke: '#fb923c', strokeWidth: 2 }}
                        activeDot={{ r: 6, fill: '#fb923c', stroke: '#fff' }}
                        isAnimationActive={false}
                      />
                    </LineChart>
                  </ResponsiveContainer>
                </div> : <p className="text-xs text-orange-100/70">
                  {historyResult.error ? `History refresh failed (${historyResult.error}).`
                    : historyResult.loading ? 'Loading history…' : 'No compatible PSI observations in this window.'}
                </p>}
              </PurpleFeatureCard>
           </Motion.div>
        </Motion.div>

      </div>
    </div>
  );
}

const AlertItem = ({ title, status, color, desc, active }) => {
  const colorMap = {
    red: 'text-red-400 bg-red-500/10 border-red-500/30',
    emerald: 'text-emerald-400 bg-emerald-500/10 border-emerald-500/30',
    purple: 'text-orange-300 bg-orange-500/10 border-orange-500/30',
  };

  const activeClasses = {
    red: 'border-red-500/50 bg-red-900/30',
    emerald: 'border-emerald-500/50 bg-emerald-900/20',
    purple: 'border-orange-500/50 bg-orange-900/20',
  };

  return (
    <div className={`p-4 rounded-2xl border backdrop-blur-md transition-all duration-300 ${active ? `${activeClasses[color]} shadow-[0_0_20px_rgba(0,0,0,0.3)]` : 'border-orange-500/25 bg-black/30'}`}>
      <div className="flex justify-between items-center mb-2">
        <span className={`text-[9px] font-black px-2 py-1 rounded-md border uppercase tracking-widest ${colorMap[color]}`}>{status}</span>
        {active && (
          <div className="relative flex h-2 w-2">
            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-red-400 opacity-75"></span>
            <span className="relative inline-flex rounded-full h-2 w-2 bg-red-500"></span>
          </div>
        )}
      </div>
      <h4 className="text-sm font-bold text-white">{title}</h4>
      <p className="text-[10px] text-orange-100/60 font-mono mt-1">{desc}</p>
    </div>
  );
};
