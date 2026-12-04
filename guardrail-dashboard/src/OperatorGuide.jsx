import React from 'react';
import PurpleFeatureCard from './PurpleFeatureCard';
import { formatObservationTime, sdkExample } from './dashboardData';

export function ConnectSdk({ model, registration, monitoring }) {
  const details = [
    ['Model ID', model?.model_id],
    ['Registered version', registration?.version],
    ['Domain', registration?.domain],
    ['Prediction type', registration?.prediction_type],
    ['Feature columns', registration?.feature_columns?.join(', ')],
    ['Monitoring', model ? monitoring.label : 'Select a registered model'],
    ['Last evaluated telemetry', formatObservationTime(monitoring.time)],
  ];
  return (
    <main className="console-page console-page--reading space-y-4">
      <h1 className="console-page-title">Connect SDK</h1>
      <PurpleFeatureCard title="Application setup" description="Send predictions from your application to the model registered with Guardrails.">
        <dl className="mb-6 grid gap-3 sm:grid-cols-2">
          {details.map(([label, value]) => <div key={label} className="min-w-0 border-b border-console-line pb-2">
            <dt className="text-xs text-console-muted">{label}</dt><dd className="break-words">{value || 'N/A'}</dd>
          </div>)}
        </dl>
        <ol className="space-y-3 list-decimal pl-5 text-sm">
          <li>Install the package. For local release testing, run <code>npm install &lt;path-to-packed-tarball&gt;</code>. Once the release is published, use <code>npm install guardrails-sdk</code>.</li>
          <li>Prepare <code>guardrail.config.json</code> as described in the package README. An authorized operator sets <code>GUARDRAIL_REGISTRATION_TOKEN</code> in the terminal and runs <code>npx guardrail register</code>.</li>
          <li>Save the one-time telemetry key in your application's secret store as <code>GUARDRAIL_API_KEY</code>. Set <code>GUARDRAIL_INGEST_URL</code> to your operator-provided ingestion URL ending in <code>/v1/ingest</code>, and match the registered feature names and units.</li>
          <li>Use your real prediction function. Send a representative batch and check the last evaluated telemetry time and Vitals after the worker processes it.</li>
        </ol>
        <pre tabIndex={0} aria-label="SDK setup code" className="console-code mt-4 text-xs text-console-accent"><code>{sdkExample(model?.model_id, registration)}</code></pre>
      </PurpleFeatureCard>
    </main>
  );
}

const help = [
  ['Prepare and register', 'Use trusted fitted artifacts and a representative reference population. Generate reference predictions with the registered model version. Supply model predictions in the CSV prediction column. Use the CLI to register and store its one-time key in a secret manager. Fairness and privacy can be unavailable or inapplicable.'],
  ['Connect your application', 'Match the training feature names, units and preprocessing. Registration uses the operator API at /api/models/register. Prediction telemetry uses the model key at /v1/ingest. Start with representative, known-good predictions and check that they were processed.'],
  ['Understand monitoring signals', 'Statistical Parity Difference (SPD) measures group disparity. The fairness card is 1 minus absolute SPD. PSI measures numerical distribution shift relative to a reference. Stability is bounded at max(0, 1 − PSI), and stable inputs can coincide with falling accuracy. OOD measures observations outside the reference distribution, and L∞ reflects extreme standardized deviations. Gini measures prediction inequality. Privacy uses non-unique record share as a proxy. Transparency is normalized SHAP attribution spread.'],
  ['Read WDAG and governance', 'The WDAG shows directed dependencies, with effective, direct and inherited status on each node. A warning or critical risk can propagate to dependent nodes. Recovery reflects later backend evaluations and can leave independent risk active. The Digital Judge gives a primary diagnosis, ordered secondary findings when recorded, rule-derived support and recommendations for the operator.'],
  ['Interpret unavailable and historical evidence', 'Normal, warning and critical describe evaluated signals. Unavailable signals include not applicable and insufficient evidence. An incomplete assessment may still contain real warnings or critical findings. A telemetry timeout means no recent successfully evaluated activity. Use the recorded observation times to distinguish historical findings from new measurements.'],
  ['Troubleshoot', 'If a registered model is still waiting, check the model ID, ingestion URL and authentication, then check the queue and worker. For repeated critical batches, compare the feature schema, preprocessing and reference population. Check protected groups and quasi-identifiers for missing fairness or privacy. For SHAP failures, check compatible artifacts, representative background data and worker errors. With stale data, service errors or an unavailable graph, confirm worker persistence and API availability. Check labeled accuracy separately when model quality changes.'],
  ['Monitoring limits', 'Domain settings select monitoring policies and carry no regulatory certification. Observed disparities, outliers and uniqueness can warrant investigation. These signals alone cannot establish discrimination, adversarial attacks or a data breach. Rule support is uncalibrated. SHAP attribution spread describes distribution across features and cannot validate the explanation. Production capacity certification is pending.'],
];

export function Help() {
  return (
    <main className="console-page console-page--reading space-y-4">
      <h1 className="console-page-title">Help</h1>
      <PurpleFeatureCard title="Operator guide" description="Operator guidance adapted from the Guardrails team handoff.">
        <div className="console-rows">
          {help.map(([title, description]) => (
            <section key={title}>
              <h3 className="mb-1 font-semibold text-console-accent">{title}</h3>
              <p className="text-sm leading-relaxed">{description}</p>
            </section>
          ))}
        </div>
      </PurpleFeatureCard>
    </main>
  );
}
