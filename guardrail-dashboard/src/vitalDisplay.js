// Shared by the cards and focused tests: null is never a numeric zero.
export function formatVitalPercentage(value) {
  return typeof value === 'number' && Number.isFinite(value)
    ? `${(value * 100).toFixed(1)}%`
    : 'N/A';
}
