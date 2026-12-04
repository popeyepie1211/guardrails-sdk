// Shared by the cards and focused tests: null is never a numeric zero.
export function formatVitalPercentage(value) {
  return Number.isFinite(value) && value >= 0 && value <= 1
    ? `${(value * 100).toFixed(1)}%`
    : 'N/A';
}

function measuredStatus(evidence) {
  return Number.isFinite(evidence?.value)
    && (evidence.availability == null || evidence.availability === 'AVAILABLE')
    && ['normal', 'warning', 'critical'].includes(evidence.status)
    ? evidence.status
    : null;
}

export function securityCardDisplay(vitals) {
  const oodStatus = measuredStatus(vitals?.metrics?.ood_score);
  const linfStatus = measuredStatus(vitals?.metrics?.linf);
  const sub = ['Mean in-distribution rate', oodStatus ? `OOD ${oodStatus}` : 'OOD status unavailable'];
  if (linfStatus === 'warning' || linfStatus === 'critical') sub.push(`L∞ ${linfStatus}`);
  return { value: formatVitalPercentage(vitals?.security), sub: sub.join(' · '), tone: oodStatus ?? 'unavailable' };
}
