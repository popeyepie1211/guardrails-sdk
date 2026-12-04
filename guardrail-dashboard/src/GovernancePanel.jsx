import React, { useState, Fragment } from 'react';
import { motion as Motion, AnimatePresence } from 'framer-motion';
import {
  Shield, AlertTriangle, Activity, ChevronDown, ChevronRight,
  Clock, GitBranch, Users, Zap, FileText, ArrowRight
} from 'lucide-react';

import { formatObservationTime, useDashboardApi } from './dashboardData';

const HEALTH_TONE = {
  INCOMPLETE: 'unavailable', CRITICAL: 'critical', UNHEALTHY: 'high',
  DEGRADED: 'warning', WATCH: 'warning', HEALTHY: 'normal',
};
const STATUS_TONE = { CRITICAL: 'critical', WARNING: 'warning', NORMAL: 'normal' };

// ── Animation variants (matches Dashboard.jsx pattern) ──
const containerVariants = {
  hidden: { opacity: 0 },
  show: { opacity: 1, transition: { staggerChildren: 0.08 } },
};

const itemVariants = {
  hidden: { opacity: 0, y: 20 },
  show: { opacity: 1, y: 0, transition: { type: 'spring', stiffness: 300, damping: 24 } },
};

// ── Reusable glass card wrapper (matches existing dashboard aesthetic) ──
const GlassCard = ({ title, icon, children }) => (
  <Motion.div
    variants={itemVariants}
    className="console-panel"
  >
    {title && (
      <div className="mb-3 flex items-center gap-2">
        {icon && <div className="text-console-accent">{icon}</div>}
        <h3 className="console-heading">{title}</h3>
      </div>
    )}
    {children}
  </Motion.div>
);

// ── Skeleton loader ──
const SkeletonLine = ({ width = 'w-full' }) => (
  <div className={`h-4 ${width} bg-console-surface rounded animate-pulse`} />
);

const SkeletonCard = () => (
  <div className="rounded border border-console-line bg-console-surface p-6 space-y-3">
    <SkeletonLine width="w-1/3" />
    <SkeletonLine />
    <SkeletonLine width="w-2/3" />
    <SkeletonLine width="w-1/2" />
  </div>
);

// ══════════════════════════════════════════════
// SUB-COMPONENTS
// ══════════════════════════════════════════════

const GovernanceHealth = ({ health, diagnosis, severity, time }) => (
  <GlassCard>
    <div className="console-context">
      <div className="flex flex-wrap items-center gap-2">
        <span className="console-badge" data-tone={HEALTH_TONE[health] ?? 'unavailable'}>{health ?? 'Unavailable'}</span>
        <span className="text-sm font-bold text-white">{diagnosis?.replaceAll('_', ' ') ?? 'Unavailable'}</span>
        <span className="text-xs text-console-muted">Severity: {severity ?? 'Unavailable'}</span>
      </div>
      {time && <div className="console-meta items-center">
        <Clock size={12} aria-hidden="true" /><time dateTime={time}>{formatObservationTime(time)}</time>
      </div>}
    </div>
  </GlassCard>
);

const DiagnosisSummary = ({ diagnosis, severity, confidence, verdict }) => (
  <GlassCard title="Diagnosis Summary" icon={<FileText size={16} />}>
    <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-4">
      <div>
        <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Diagnosis</div>
        <div className="text-white font-bold text-sm">{diagnosis?.replaceAll('_', ' ') ?? 'Unavailable'}</div>
      </div>
      <div>
        <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Severity</div>
        <div className={`text-sm font-bold ${severity === 'CRITICAL' ? 'text-console-critical' : severity === 'HIGH' ? 'text-console-accent' : severity === 'MEDIUM' ? 'text-amber-400' : 'text-slate-300'}`}>
          {severity}
        </div>
      </div>
      <div>
        <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Rule support (uncalibrated)</div>
        <div className="text-white font-bold text-sm">{Number.isFinite(confidence) ? `${(confidence * 100).toFixed(0)}%` : '—'}</div>
      </div>
    </div>
    {verdict && (
      <div className="mt-3 text-xs text-console-muted leading-relaxed border-t border-console-line pt-3">
        {verdict}
      </div>
    )}
  </GlassCard>
);

const MetricEvidenceTable = ({ evidence }) => {
  if (!evidence || evidence.length === 0) return null;
  return (
    <GlassCard title="Decision Evidence" icon={<Activity size={16} />}>
      <div className="min-w-0 overflow-x-auto" tabIndex={0} role="region" aria-label="Scrollable evidence table">
        <table className="console-table">
          <thead>
            <tr className="border-b border-console-line">
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Signal</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Source</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Status</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Strength</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Detail</th>
            </tr>
          </thead>
          <tbody>
            {evidence.map((item, idx) => (
              <tr key={idx} className="border-b border-console-line hover:bg-console-surface transition-colors">
                <td className="py-2.5 px-3 text-white">{item.signal}</td>
                <td className="py-2.5 px-3 text-console-muted">{item.source}</td>
                <td className="py-2.5 px-3">
                  <span className="console-badge uppercase" data-tone={STATUS_TONE[item.status?.toUpperCase()] ?? 'unavailable'}>
                    {item.status}
                  </span>
                </td>
                <td className="py-2.5 px-3 text-white">{Number.isFinite(item.strength) ? item.strength.toFixed(2) : '—'}</td>
                <td className="py-2.5 px-3 text-console-muted max-w-[250px] truncate">{item.detail}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </GlassCard>
  );
};

const WdagGraph = ({ wdagContribution }) => {
  if (!wdagContribution) return null;
  const { summary, critical_nodes = [], warning_nodes = [], propagation_edges = [] } = wdagContribution;

  return (
    <GlassCard title="WDAG Contribution" icon={<GitBranch size={16} />}>
      {summary && (
        <p className="text-xs text-console-muted leading-relaxed mb-4">{summary}</p>
      )}
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        {critical_nodes.length > 0 && (
          <div>
            <div className="text-[10px] font-bold text-console-critical/80 uppercase tracking-wider mb-2">Critical Nodes</div>
            <div className="space-y-1.5">
              {critical_nodes.map((node, i) => (
                <div key={i} className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-red-500/10 border border-red-500/20">
                  <div className="w-2 h-2 rounded-full bg-red-500" />
                  <span className="text-xs text-red-300">{node.replace(/_/g, ' ')}</span>
                </div>
              ))}
            </div>
          </div>
        )}
        {warning_nodes.length > 0 && (
          <div>
            <div className="text-[10px] font-bold text-amber-400/80 uppercase tracking-wider mb-2">Warning Nodes</div>
            <div className="space-y-1.5">
              {warning_nodes.map((node, i) => (
                <div key={i} className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/20">
                  <div className="w-2 h-2 rounded-full bg-amber-500" />
                  <span className="text-xs text-amber-300">{node.replace(/_/g, ' ')}</span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
      {propagation_edges.length > 0 && (
        <div className="mt-4">
          <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-2">Propagation Path</div>
          <div className="flex flex-wrap items-center gap-2">
            {propagation_edges.map((edge, i) => (
              <Fragment key={i}>
                <span className="text-xs text-white px-2 py-1 rounded bg-console-surface border border-console-line">
                  {edge.source.replace(/_/g, ' ')}
                </span>
                <ArrowRight size={14} className="text-console-accent" />
                <span className="text-xs text-white px-2 py-1 rounded bg-console-surface border border-console-line">
                  {edge.target.replace(/_/g, ' ')}{Number.isFinite(edge.weight) && ` (${edge.weight})`}
                </span>
              </Fragment>
            ))}
          </div>
        </div>
      )}
      {critical_nodes.length === 0 && warning_nodes.length === 0 && propagation_edges.length === 0 && (
        <p className="text-xs text-console-muted italic">No affected nodes detected in the WDAG for this decision.</p>
      )}
    </GlassCard>
  );
};

const AffectedComponents = ({ components }) => {
  if (!components || components.length === 0) return null;
  return (
    <GlassCard title="Affected Components" icon={<Users size={16} />}>
      <div className="min-w-0 overflow-x-auto" tabIndex={0} role="region" aria-label="Scrollable evidence table">
        <table className="console-table">
          <thead>
            <tr className="border-b border-console-line">
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Name</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Status</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Owner</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Upstream</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Downstream</th>
            </tr>
          </thead>
          <tbody>
            {components.map((comp, idx) => (
              <tr key={idx} className="border-b border-console-line hover:bg-console-surface transition-colors">
                <td className="py-2.5 px-3 text-white">{(comp.name || '').replace(/_/g, ' ')}</td>
                <td className="py-2.5 px-3">
                  <span className="console-badge uppercase" data-tone={STATUS_TONE[comp.status?.toUpperCase()] ?? 'unavailable'}>
                    {comp.status}
                  </span>
                </td>
                <td className="py-2.5 px-3 text-console-muted">{comp.owner}</td>
                <td className="py-2.5 px-3 text-console-muted text-[10px]">
                  {(comp.upstream || []).length > 0 ? comp.upstream.map(u => u.replace(/_/g, ' ')).join(', ') : '—'}
                </td>
                <td className="py-2.5 px-3 text-console-muted text-[10px]">
                  {(comp.downstream || []).length > 0 ? comp.downstream.map(d => d.replace(/_/g, ' ')).join(', ') : '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </GlassCard>
  );
};

const RecommendedAction = ({ recommendedAction, governanceAction }) => {
  const actionPlan = governanceAction?.action_plan;

  return (
    <GlassCard title="Recommended Action" icon={<Zap size={16} />}>
      <div className="flex items-center gap-3 mb-4">
        <span className="console-badge" data-tone="accent">
          {recommendedAction?.replaceAll('_', ' ') ?? 'Unavailable'}
        </span>
        {actionPlan?.urgency && (
          <span className="console-badge" data-tone={actionPlan.urgency === 'IMMEDIATE' ? 'critical' : 'accent'}>
            {actionPlan.urgency}
          </span>
        )}
      </div>

      <p className="mb-3 text-xs text-console-muted">Review these recommendations with the responsible operator.</p>
      {actionPlan && (
        <div className="space-y-3">
          {actionPlan.owner_hint && (
            <div>
              <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Owner</div>
              <div className="text-xs text-white">{actionPlan.owner_hint}</div>
            </div>
          )}
          {actionPlan.rationale && actionPlan.rationale.length > 0 && (
            <div>
              <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Rationale</div>
              <ul className="space-y-1">
                {actionPlan.rationale.map((r, i) => (
                  <li key={i} className="text-xs text-console-muted flex items-start gap-2">
                    <span className="text-console-accent mt-0.5">•</span> {r}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {actionPlan.supporting_actions && actionPlan.supporting_actions.length > 0 && (
            <div>
              <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Supporting Actions</div>
              <div className="flex flex-wrap gap-2">
                {actionPlan.supporting_actions.map((action, i) => (
                  <span key={i} className="text-[10px] px-2 py-1 rounded bg-console-surface border border-console-line text-console-muted">
                    {action.replace(/_/g, ' ')}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </GlassCard>
  );
};

const SecondaryFindings = ({ record }) => {
  const findings = record.decision_json?.findings ?? record.report_json?.decision?.findings;
  if (!Array.isArray(findings) || !findings.length) return null;
  return (
    <GlassCard title="Secondary findings" icon={<Activity size={16} />}>
      <ol className="list-decimal pl-5 space-y-3">
        {findings.map((finding, index) => (
          <li key={`${finding.diagnosis}-${index}`}>
            <p className="text-sm text-white">{finding.diagnosis?.replaceAll('_', ' ')}</p>
            <p className="text-xs text-console-muted">Rule support (uncalibrated) {Number.isFinite(finding.confidence) ? `${(finding.confidence * 100).toFixed(0)}%` : 'N/A'}</p>
            {finding.evidence?.map((item, i) => <p key={i} className="text-xs text-console-muted">{item.signal} · {item.status} · {item.detail}</p>)}
          </li>
        ))}
      </ol>
    </GlassCard>
  );
};

const ReportHistoryRow = ({ record }) => {
  const [expanded, setExpanded] = useState(false);
  const healthTone = HEALTH_TONE[record.governance_health] ?? 'unavailable';

  return (
    <>
      <tr className="border-b border-console-line hover:bg-console-surface transition-colors" data-batch-id={record.batch_id}>
        <td className="py-2.5 px-3 text-console-muted">
          <button type="button" aria-expanded={expanded} onClick={() => setExpanded(prev => !prev)} className="flex items-center gap-2">
            {expanded ? <ChevronDown size={12} className="text-console-accent" /> : <ChevronRight size={12} className="text-console-accent" />}
            {formatObservationTime(record.time)}
          </button>
        </td>
        <td className="py-2.5 px-3 text-white text-[10px]">{record.batch_id}</td>
        <td className="py-2.5 px-3 text-white text-xs">{(record.diagnosis || '').replace(/_/g, ' ')}</td>
        <td className="py-2.5 px-3">
          <span className="console-badge" data-tone={record.severity?.toLowerCase() ?? 'unavailable'}>
            {record.severity}
          </span>
        </td>
        <td className="py-2.5 px-3">
          <span className="console-badge" data-tone={healthTone}>
            {record.governance_health ?? 'Unavailable'}
          </span>
        </td>
      </tr>
      <AnimatePresence>
        {expanded && (
          <tr>
            <td colSpan={5} className="p-0">
              <Motion.div
                initial={{ height: 0, opacity: 0 }}
                animate={{ height: 'auto', opacity: 1 }}
                exit={{ height: 0, opacity: 0 }}
                transition={{ duration: 0.25 }}
                className="overflow-hidden"
              >
                <div className="px-6 py-4 bg-console-surface border-b border-console-line space-y-3">
                  <p className="text-xs text-console-muted">
                    {record.model_id} · {record.batch_id ?? 'Batch ID unavailable'} · {formatObservationTime(record.time)}
                    {record.report_json?.report_id && ` · ${record.report_json.report_id}`}
                  </p>
                  {record.report_json ? <p className="text-xs text-console-muted">Historical decision</p>
                    : <p className="text-xs text-console-muted">Full report unavailable for this decision.</p>}
                  <DiagnosisSummary diagnosis={record.diagnosis} severity={record.severity} confidence={record.confidence} verdict={record.verdict} />
                  <RecommendedAction recommendedAction={record.recommended_action} governanceAction={record.report_json?.recommended_governance_action} />
                  <SecondaryFindings record={record} />
                  <MetricEvidenceTable evidence={record.decision_json?.evidence} />
                  {record.report_json?.executive_summary && (
                    <div>
                      <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Executive Summary</div>
                      <p className="text-xs text-console-muted leading-relaxed">{record.report_json.executive_summary}</p>
                    </div>
                  )}
                  {record.report_json?.governance_impact && record.report_json.governance_impact.length > 0 && (
                    <div>
                      <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Governance Impact</div>
                      <ul className="space-y-1">
                        {record.report_json.governance_impact.map((impact, i) => (
                          <li key={i} className="text-xs text-console-muted flex items-start gap-2">
                            <span className="text-console-accent mt-0.5">•</span> {impact}
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {record.report_json?.metric_evidence && record.report_json.metric_evidence.length > 0 && (
                    <div>
                      <div className="text-[11px] font-semibold text-console-muted uppercase tracking-wider mb-1">Metric Evidence</div>
                      <div className="flex flex-wrap gap-2">
                        {record.report_json.metric_evidence.map((m, i) => (
                          <span key={i} className="console-badge" data-tone={STATUS_TONE[m.status?.toUpperCase()] ?? 'unavailable'}>
                            {m.label}: {m.value != null ? m.value : '—'} ({m.status})
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              </Motion.div>
            </td>
          </tr>
        )}
      </AnimatePresence>
    </>
  );
};

const ReportHistory = ({ modelId }) => {
  const { data, loading, error } = useDashboardApi(`/api/governance/history?model_id=${encodeURIComponent(modelId)}&limit=20`);
  const history = Array.isArray(data) ? data.filter(record => record.model_id === modelId) : [];

  if (loading) {
    return (
      <GlassCard title="Report History" icon={<Clock size={16} />}>
        <div className="space-y-2">
          <SkeletonLine />
          <SkeletonLine width="w-3/4" />
          <SkeletonLine width="w-1/2" />
        </div>
      </GlassCard>
    );
  }

  if (error) {
    return (
      <GlassCard title="Report History" icon={<Clock size={16} />}>
        <div className="flex items-center gap-2 text-console-critical text-xs">
          <AlertTriangle size={14} />
          Failed to load governance history: {error}
        </div>
      </GlassCard>
    );
  }

  if (history.length === 0) {
    return (
      <GlassCard title="Report History" icon={<Clock size={16} />}>
        <p className="text-xs text-console-muted italic">No governance history available for this model.</p>
      </GlassCard>
    );
  }

  return (
    <GlassCard title="Report History" icon={<Clock size={16} />}>
      <p className="text-[10px] text-console-muted mb-3">Select a decision time to expand its report.</p>
      <div className="min-w-0 overflow-x-auto" tabIndex={0} role="region" aria-label="Scrollable evidence table">
        <table className="console-table">
          <thead>
            <tr className="border-b border-console-line">
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Time</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Batch ID</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Diagnosis</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Severity</th>
              <th className="text-left py-2 px-3 text-console-muted font-bold uppercase tracking-wider">Health</th>
            </tr>
          </thead>
          <tbody>
            {history.map(record => (
              <ReportHistoryRow key={`${record.batch_id ?? ""}-${record.time}`} record={record} />
            ))}
          </tbody>
        </table>
      </div>
    </GlassCard>
  );
};

// ══════════════════════════════════════════════
// MAIN GOVERNANCE PANEL
// ══════════════════════════════════════════════

export default function GovernancePanel({ modelId, latest }) {
  const { error, loading } = latest;
  const data = latest.data?.model_id === modelId ? latest.data : null;
  const isEmpty = !data || data.data === null;

  // ── Loading state ──
  if (loading) {
    return (
      <div className="console-page space-y-4">
        <div className="flex items-center gap-3 mb-2">
          <div className="animate-spin rounded-full h-5 w-5 border-2 border-console-line border-t-transparent" />
          <span className="text-sm text-console-muted font-bold uppercase tracking-wider">Loading Governance Data…</span>
        </div>
        <SkeletonCard />
        <div className="console-charts">
          <SkeletonCard />
          <SkeletonCard />
        </div>
        <SkeletonCard />
      </div>
    );
  }

  // ── Error state ──
  if (error) {
    return (
      <div className="console-page">
        <div className="rounded border border-red-500/30 bg-red-500/5 p-8 flex items-center gap-4">
          <AlertTriangle size={24} className="text-console-critical flex-shrink-0" />
          <div>
            <h3 className="text-white font-bold text-sm mb-1">Failed to Load Governance Data</h3>
            <p className="text-red-300/70 text-xs">Could not reach the governance API. Please check that the backend is running.</p>
            <p className="text-console-critical/50 text-[10px] mt-1">{error}</p>
          </div>
        </div>
      </div>
    );
  }

  // ── Empty state ──
  if (isEmpty) {
    return (
      <div className="console-page">
        <div className="rounded border border-console-line bg-console-surface p-12 text-center">
          <Shield size={40} className="text-console-accent mx-auto mb-4" />
          <h3 className="text-white font-bold text-lg mb-2">No Governance Data Available</h3>
          <p className="text-console-muted text-sm">
            No governance decisions have been recorded yet for model <span className="text-console-accent">{modelId}</span>.
          </p>
          <p className="text-console-muted text-xs mt-2">
            Governance data will appear here once the Digital Judge has processed at least one batch for this model.
          </p>
        </div>
      </div>
    );
  }

  // ── Data state ──
  const evidence = data.decision_json?.evidence || [];
  const affectedComponents = data.report_json?.affected_components || [];
  const wdagContribution = data.report_json?.wdag_contribution || null;
  const governanceAction = data.report_json?.recommended_governance_action || null;

  return (
    <Motion.div
      variants={containerVariants}
      initial="hidden"
      animate="show"
      className="console-page space-y-4"
    >
      <h1 className="console-page-title">Governance</h1>
      {(data.metrics_json?.evidence_freshness === 'historical' || data.report_json?.evidence_freshness === 'historical') && (
        <p className="text-sm text-console-accent">Telemetry timed out. The evidence below is from earlier measurements.</p>
      )}
      {/* Health Banner */}
      <Motion.div variants={itemVariants}>
        <GovernanceHealth
          health={data.governance_health}
          diagnosis={data.diagnosis}
          severity={data.severity}
          time={data.time}
        />
      </Motion.div>

      {/* Diagnosis + Evidence */}
      <div className="console-charts">
        <Motion.div variants={itemVariants}>
          <DiagnosisSummary
            diagnosis={data.diagnosis}
            severity={data.severity}
            confidence={data.confidence}
            verdict={data.verdict}
          />
        </Motion.div>
        <Motion.div variants={itemVariants}>
          <RecommendedAction
            recommendedAction={data.recommended_action}
            governanceAction={governanceAction}
          />
        </Motion.div>
      </div>

      <SecondaryFindings record={data} />

      {/* Evidence Table */}
      <Motion.div variants={itemVariants}>
        <MetricEvidenceTable evidence={evidence} />
      </Motion.div>

      {/* WDAG + Affected Components */}
      <div className="console-charts">
        <Motion.div variants={itemVariants}>
          <WdagGraph wdagContribution={wdagContribution} />
        </Motion.div>
        <Motion.div variants={itemVariants}>
          <AffectedComponents components={affectedComponents} />
        </Motion.div>
      </div>

      {/* History */}
      <Motion.div variants={itemVariants}>
        <ReportHistory modelId={modelId} />
      </Motion.div>
    </Motion.div>
  );
}
