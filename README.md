## Installation

Install a published SDK version from your configured npm registry. For a
local release candidate, install the freshly built archive by its path.

```bash
npm install guardrails-sdk
npm install /path/to/guardrails-sdk-1.0.0.tgz
```

The SDK package provides the telemetry client and registration CLI. Run the
monitoring services locally or obtain your self-hosted service URLs from your
operator. Package availability on npm does not provide a hosted monitoring
service. See the [operator runbook](https://github.com/popeyepie1211/guardrails-sdk/blob/main/RUNBOOK.md)
for clean installation and upgrade steps. The
release verification runtime is Node.js 24, Python 3.12, PostgreSQL 15 with
TimescaleDB, and Redis 7. For trusted scikit-learn 1.6.1 artifacts, use the
compatible pinned scientific stack in `requirements.txt` and reverify native
loading, prediction and SHAP whenever an artifact or runtime changes.

## Register a model

From your project directory, create `guardrail.config.json` with the registration fields and paths to your local artifacts:

```json
{
  "apiBaseUrl": "http://127.0.0.1:8002",
  "model_id": "my_model",
  "model_name": "My Model",
  "domain": "standard",
  "prediction_type": "binary",
  "feature_columns": ["age", "group"],
  "numerical_features": ["age"],
  "categorical_features": ["group"],
  "quasi_identifier_columns": ["group"],
  "model_file": "./model.joblib",
  "historical_data_file": "./history.csv",
  "shap_background_file": "./background.csv"
}
```

`apiBaseUrl` is the URL of your running Guardrails backend. Use HTTPS outside local loopback development. The historical CSV requires at least ten representative rows, the configured columns, and a finite `prediction` column. `numerical_features` must be nonempty. `shap_background_file` is required and must contain representative model input columns in their original representation. The model must be a trusted fitted `.joblib` or `.pkl` artifact compatible with the server environment. Optional fields are `model_version`, `prediction_column`, `protected_attributes`, and `preprocessor_file`. Historical/background files must be CSV. `quasi_identifier_columns: []` disables optional privacy; protected groups may be omitted. Registration exercises genuine inference, SHAP, required baselines and the monitoring engine before issuing a key. This establishes initial readiness for the tested historical inputs, not every possible future input.

Run this after installing the SDK in your project:

```powershell
$env:GUARDRAIL_REGISTRATION_TOKEN = '<operator credential supplied securely>'
npx guardrail register
Remove-Item Env:GUARDRAIL_REGISTRATION_TOKEN
```

The CLI calls `POST /api/models/register` with `Authorization: Bearer <operator credential>`. It requires `GUARDRAIL_REGISTRATION_TOKEN` from the process environment, never the JSON config, and refuses redirects. It prints the newly issued, separate model telemetry key once and never saves it. Store that key securely; never commit it. SDK initialization does not register models. `API_KEY_PEPPER` belongs only on the backend and ingestion server.

Before reading artifacts, the CLI checks every required and optional file against `MAX_ARTIFACT_SIZE_MB` (default 500 MiB) and the entire multipart body, including headers and metadata, against `MAX_REGISTRATION_REQUEST_MB` (default 100 MiB). If the operator changed those limits on the server, set the same whole-number values in the CLI environment.

The CLI gives the HTTP upload and response five minutes, including server-side baseline and SHAP computation. Set `GUARDRAIL_REGISTRATION_TIMEOUT_MS` to a whole number from 1 to 3,600,000 for a different deadline. A timed-out request may have registered the model. Check `GET /api/models/{model_id}/status` and reconcile the registration with your operator before retrying. The CLI makes a single attempt.

### Trusted operator boundary and server configuration

Registration is trusted-operator-only. Missing/incorrect authorization returns 401; missing server token configuration returns 503. Authorization runs before multipart body parsing, artifact loading/storage, baseline generation, database mutation, or key issuance. A constant-time comparison is used. Authorized multipart bodies are bounded by `MAX_REGISTRATION_REQUEST_MB` (default 100 MB aggregate, including overhead); each file is also bounded by `MAX_ARTIFACT_SIZE_MB` (default 500 MB). Configure both limits deliberately. Deploy a reverse proxy with upload, timeout, concurrency and access limits as well.

**Pickle/joblib deserialization can execute code. Authentication does not make arbitrary uploaded artifacts safe.** Never distribute this operator credential to untrusted customers. Load only reviewed, trusted artifacts. Public deployments require HTTPS and suitable network/access restrictions; a separate public onboarding system is outside this release.

All production database paths use explicit `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD`. There are no built-in credential/database fallbacks. An explicitly empty password supports operator-configured local trust authentication; production must use appropriate database authentication. Use the same database settings for the API, ingestion, worker, setup and baseline/key utilities. Existing demo/scratch scripts are not production entry points.

In each server terminal, inject settings from your deployment secret manager. The following PowerShell placeholders illustrate the contract; do not paste real credentials into committed files or shared terminal history:

```powershell
$env:DB_HOST = '<database host>'
$env:DB_PORT = '<database port>'
$env:DB_NAME = '<database name>'
$env:DB_USER = '<database user>'
$env:DB_PASSWORD = '<database password>'
$env:REDIS_URL = '<isolated or deployment Redis URL>'
$env:ARTIFACT_STORAGE_ROOT = '<absolute shared artifact directory>'
$env:API_KEY_PEPPER = '<existing server-side pepper>'
# API registration server and authorized operator CLI only:
$env:GUARDRAIL_REGISTRATION_TOKEN = '<operator registration secret>'
```

Start the existing services in separate terminals with their required environment configured:

```powershell
# Existing configured PostgreSQL/TimescaleDB and Redis must already be running.
# For a NEW empty database only: .\.venv\Scripts\python.exe setup_database.py
.\.venv\Scripts\python.exe -m uvicorn dbapi:app --host 127.0.0.1 --port 8002
# Separate terminal: ingestion needs DB_*, Redis URL, and the same pepper.
npm run start:ingestion
# Separate terminal: worker needs DB_*, Redis URL, and access to the artifacts.
.\.venv\Scripts\python.exe worker_auditor.py
# Optional dashboard terminal:
npm --prefix guardrail-dashboard run dev
```

The API and worker must share artifact storage. Registration serializes one model ID using a transaction-scoped PostgreSQL advisory lock, then uses existing unique constraints and insert-only persistence. It exclusively reserves a new model directory; existing directories/records return 409 and are never overwritten or removed by failed attempts. Normal failures roll back the database and clean only that attempt's files. Database/filesystem operations are not jointly atomic: crashes can leave orphan directories, and a lost commit acknowledgement can leave a committed model without the caller receiving its key. Prepared artifacts are retained on ambiguous commit failure for operator reconciliation. Check status before retrying; do not automatically delete artifacts or rotate keys. The baseline persistence utility also rejects duplicate database model IDs.

## Quick Start

Instrument your ML model with Guardrails to capture predictions and vitals:

```javascript
import Guardrail from 'guardrails-sdk';

// Use the model ID and API key returned by `npx guardrail register`.
Guardrail.init({
  apiKey: process.env.GUARDRAIL_API_KEY,
  modelId: 'my_model',
  endpoint: 'http://localhost:3000/v1/ingest', // Ingestion service for the same deployment
  domain: 'standard',
  predictionType: 'binary',
  nodeName: 'risk_classifier'
});

// Wrap your model's predict method
const model = Guardrail.wrap({
  predict: async (input) => {
    // Your ML model logic here
    return { score: 0.87, label: 'approved' };
  }
});

// Use your model—predictions are automatically captured
const result = await model.predict({ amount: 5000, credit_score: 720 });
console.log(result);
```

## Configuration

- `apiKey`: The one-time authentication key returned by registration. Load it from a secret environment or secret manager.
- `modelId`: Unique identifier for your model.
- `endpoint`: Set the operator-provided ingestion URL for the same deployment where you registered the model. Use the explicit endpoint in the quick-start example for local development.
- `domain`: Use the registered domain: `standard`, `finance`, or `healthcare`.
- `predictionType`: Use the registered prediction contract, with outputs in the same representation as the historical reference.
- `nodeName`: Name of the decision node being monitored.

`onError(error, context)` receives SDK errors. Transport errors expose a safe message and, when available, `error.response.status`. Timeouts use `error.code === 'ETIMEDOUT'`. Transport classifications are `auth`, `validation`, and `network` (including server failures and timeouts). The batch ID stays the same across delivery retries.

Await `flush()` to send queued telemetry and wait for batches already in flight. Await `shutdown()` to stop capture and drain those batches with the normal retry policy. Both return `false` if any batch they waited for failed. Calling `shutdown()` again returns the same result. Wrapped predictions keep running after shutdown and report `context.type === 'shutdown'` when an `onError` callback is configured. Call `init()` again to resume capture for new predictions.

## Architecture

### Dashboard data

Vitals, graphs and governance use persisted, model-specific observations. The selected model refreshes about every three seconds after successful requests, and the model list refreshes about every ten seconds. The drift chart shows raw PSI from versioned observations over the last 24 hours and leaves gaps for older measurement semantics. Registration alone has no persisted WDAG trace. The graph first becomes available after an evaluated batch, and newer governance records provide heartbeat transitions between batches.

The dashboard marks measurements older than ten minutes as stale and uses worker-recorded transitions for telemetry timeouts. Inference latency is unavailable through the monitoring API. Model version is registration metadata and the APIs scope monitoring reads by model ID.
The Figma-inspired dashboard includes Connect SDK instructions for the selected
model and Help for interpreting measurements and evidence states.

### Monitoring score compatibility

The stability card is a bounded display index, `max(0, 1 - PSI)`, shown as a
percentage. It is not a probability or a calibrated health guarantee: PSI 0
maps to 100%, and PSI 1 or greater saturates at 0%. Raw PSI remains unchanged
in `metrics.psi.value` for thresholds, governance and dashboard trends. Legacy
stored cards are not rewritten.
Current PSI counts observations below and above the fitted reference bounds in
separate bins. Recompute the reference before comparing new PSI values with a
baseline. The dashboard leaves earlier PSI points out of current trend lines.

Security displays `1 - OOD fraction` and uses the OOD threshold status. The
worker also records L-infinity, the maximum standardized input deviation, as
separate evidence. WDAG and the Digital Judge use broader batch evidence.
Prediction Gini measures output inequality. It does not by itself measure
accuracy or fairness. The privacy metric is one minus the fraction of records
with unique quasi-identifier combinations. A lower score indicates greater
potential exposure under that proxy.

Fairness and privacy are optional measurements, not optional validation. Their
cards can be null, with `availability` and `reason` in the corresponding JSON
metric entry: `AVAILABLE`, `NOT_APPLICABLE`, or `INSUFFICIENT_EVIDENCE`. Unexpected
computation failures are `ERROR` and fail the batch, rather than becoming N/A.
Regression SPD, absent protected-group configuration, and explicitly empty
`quasi_identifier_columns: []` do not create substitute measurements. Insufficient
group observations or optional baselines also remain explicit. Raw observations
are retained where available, but a card without a compatible baseline is null.

Successful processing still requires valid finite predictions/features,
numerical reference distributions, measured PSI/L-infinity/OOD, compatible real
SHAP evidence and their required baselines. These requirements preserve useful
monitoring coverage; they are not waived to make a model appear healthy.
`metrics.evaluation_complete` distinguishes full five-card coverage from partial
coverage. Overall warning/critical status still reflects genuine available
signals. It is not a claim that unavailable dimensions are normal. The dashboard
shows N/A with reasons, and governance records incomplete assessments without
inventing confidence or reporting missing evidence as healthy.

Latest, history and model APIs preserve null and include JSON metric evidence.
Aggregate statistics exclude null values (SQL AVG behavior); use the accompanying
`fairness_measurements` and `privacy_measurements` counts to understand coverage.
Corrected SHAP baselines must be recomputed from actual artifacts and historical
evidence; old statistics must not simply be relabelled. Model-runtime versions
and raw/preprocessed feature alignment must be verified before upgrading them.
The worker computes SHAP from the trusted fitted artifacts and background.
For mixed raw inputs, the model-agnostic explainer masks reversible category
codes and decodes them before the fitted pipeline runs. Each attribution still
corresponds to one raw input column.
It normalizes the mean absolute attribution mass across the features, then
computes Shannon entropy divided by the log of the feature count. The
`feature_attribution_entropy_v1` score describes attribution spread. Zero
attribution mass is unavailable and a single nonzero feature has spread 1
by convention. Keep the explainer, feature representation, output and
background consistent across reference windows and live batches.
Permutation-based SHAP measurements can vary between independent calculations
with identical fitted artifacts and reference inputs. Restoring an approved
baseline preserves its reference statistics. Live measurements continue to
use permutation sampling.

#### Governance state and activity checks

Threshold history is isolated by model and a fingerprint of the baseline,
monitoring metadata and domain threshold configuration. Batch SHAP arrays and
display names are excluded. Engines remain batch-specific; each model retains
the last five genuine evaluated statuses per metric. Unavailable optional
measurements are not normal observations. Failed/uncommitted batches restore
the prior runtime state and do not advance threshold history or recovery.

The existing threshold rules are unchanged: standard persistence examines the
previous three evaluated statuses, so a non-extreme repeated deviation becomes
critical on the fourth observation. Extreme and zero-variance behavior remains
unchanged. WDAG critical-to-green recovery still needs two valid normal
observations. Insufficient applicable evidence does not confirm recovery;
legitimately inapplicable dimensions do not prevent applicable risks recovering.

WDAG keeps direct evidence separate from inherited risk and recomputes
inheritance in DAG order. The existing edge rule is a propagation gate at weight
`>= 0.5`, not a continuous weighted-average score. Production topology and its
unit weights are unchanged. Cycles are rejected before graph mutation.

Compact, versioned runtime checkpoints are stored in the existing metrics JSON,
alongside genuine vitals and governance records. Compatible committed checkpoints
restore threshold history, direct recovery state and actual activity timestamps
after worker restart. Changed configurations reset state. Legacy records without
a compatible checkpoint are not used to guess histories or last-seen times.
No new tables or deployment migration are required for these governance changes.

Only successfully evaluated telemetry refreshes `Data_Stream` activity. Internal
graph stages do not acquire fictional SDK heartbeats. The worker checks observed
models on its existing polling loop, including empty-queue periods; it does not
add a background thread or an SDK heartbeat event. The existing timeout is ten
minutes, with detection limited by the polling interval and worker processing.
Never-observed models are not automatically declared failed. A timeout records a
deduplicated governance/activity transition, not fabricated prediction vitals.
Last measured metrics are explicitly historical during silence. Resumed valid
telemetry records recovery without erasing independent active risks.

`TELEMETRY_TIMEOUT` means activity is overdue, not that an SDK crash is proven.
Missing evidence yields an incomplete assessment rather than healthy governance.
Rule-derived confidence/support is not a calibrated probability or prediction
accuracy; insufficient current evidence has null support. Monitoring still cannot
run while the sole worker is blocked in a long calculation or unavailable.
The single-worker recovery and replay contract is described below.
The Digital Judge reports `INSUFFICIENT_EVIDENCE` when relevant evidence is
missing and it has no stronger diagnosis. `INCOMPLETE` marks incomplete
evidence coverage. The primary finding takes precedence over ordered secondary
findings. A current unresolved direct-critical node can trigger
`SYSTEM_INSTABILITY` and human review when the Judge would otherwise return
`NORMAL`. Recommendations inform an operator decision.

#### Recoverable telemetry processing

Redis 6.2+ is required. Authenticated ingestion writes once to `vitals_queue` and
returns 201 only after enqueue succeeds. Old `vitals_queue:<model_id>` copies are
no longer written or consumed; they are not automatically deleted or replayed.
The worker uses `BLMOVE RIGHT LEFT` to claim into `vitals_processing`, retains
that entry until its database transaction commits, and then removes that exact
claim. Restart processes the oldest in-flight entry before newer pending work.
This is recoverable at-least-once processing, not exactly-once message delivery.

One worker per database/deployment is enforced with a PostgreSQL session advisory
lock on the processing connection. A second compatible worker exits without
claiming work. A lost owning database session exits nonzero; configure the
existing process supervisor to restart with a delay of at least five seconds.
Old workers do not honor this lock and MUST be stopped before upgrade. API,
worker and database must belong to the same Redis/deployment; multi-worker
or cross-deployment queue sharing is unsupported.

`processed_batches` is an ordinary PostgreSQL ledger keyed by `(model_id,
batch_id)`. Its SHA-256 digest covers payload and monitoring metadata, excluding
transport timestamps. The ledger, vitals, SHAP, node/activity records and
governance commit together. Required governance failure rolls back the batch.
A matching replay restores committed runtime state without recalculation or new
activity. A conflicting payload is quarantined. The SDK now generates UUID batch
IDs once per logical send; retries preserve the same ID/envelope. Custom
producers must likewise reuse an ID only for retries of identical content.

Malformed/invalid evidence and identity conflicts move atomically to the existing
`vitals_dead_letter` list. The original envelope remains available for review;
failed destination writes retain the processing copy. Transient/unclassified
infrastructure failures retain work and back off five seconds. There is no
bounded persistent retry counter: unresolved infrastructure problems require
operator intervention and may delay later work. Never silently evict accepted
work. Review/fix the cause before replaying dead letters; do not reuse a committed
identity for modified content or automatically replay historical duplicate copies.

Application crash recovery requires Redis itself to retain accepted data.
Configure suitable Redis persistence, backup/replication and `maxmemory-policy
noeviction`; account for the configured fsync/failover loss window. A processing
list cannot protect data lost by Redis storage. Monitor pending, processing and
dead-letter lengths and database/supervisor errors. Retain ledger identities for
as long as replay is possible; pruning them removes that replay protection.

Upgrade procedure (operator action; no deployment migration was applied here):

1. Inspect queue counts/identities and stop incompatible producers/workers.
   Preserve/export accepted pending/in-flight work and back up the database.
2. Apply the reviewed optional-vitals migration if still needed, then:

   ```powershell
   psql --dbname $env:GUARDRAIL_MIGRATION_DSN -X -v ON_ERROR_STOP=1 -f migrations/002_batch_processing.sql
   ```

3. Reconcile pre-upgrade pending identities with retained database history before
   resuming. Existing committed IDs without ledger digests are quarantined, not
   assumed unprocessed. Retention-pruned history cannot establish an old batch's
   identity; it requires separate operator evidence. No historical backfill or
   duplicate cleanup is performed by this migration.
4. Start compatible ingestion and exactly one worker; it recovers in-flight work.
   Verify fresh authenticated telemetry, committed effects and queue counts.
5. Reconcile legacy per-model copies only with separate approval; never bulk
   replay them. Rollback requires stopped consumers and reconciliation of all
   claims. Preserve the additive ledger/index and exports while replay remains
   possible; reverting to destructive old consumers is not a safe automatic rollback.

#### Optional-vital database upgrade (operator action)

New databases created with `setup_database.py` allow null fairness/privacy.
Existing databases require the explicit migration below **before deploying the
optional-vital writer**. It is never applied automatically by the SDK or worker.
Back up the target database first and confirm the DSN points to the intended
deployment. Supply credentials securely; do not put them in source control.

```powershell
psql --dbname $env:GUARDRAIL_MIGRATION_DSN -X -v ON_ERROR_STOP=1 -f migrations/001_optional_vitals.sql
```

The migration is transactional and idempotent. It checks table/column
prerequisites, uses bounded lock/statement timeouts, and changes only fairness
and privacy nullability. It does not update rows, indexes, hypertables, models,
artifacts, baselines or API-key hashes. Retry only after diagnosing prerequisites
or lock contention. No deployment migration was applied during verification.

Rollback normally leaves the additive nullable schema in place while restoring
the previous compatible application version. Do not restore NOT NULL if null
records exist, and never replace those nulls with invented measurements or
delete history to force rollback. A stricter schema rollback needs a separately
approved data-preserving plan. Baseline upgrades require secure backups and
offline validation; do not rerun registration or rotate model keys.

Guardrails uses separate client and monitoring services:

- **SDK (npm package)**: Lightweight client that intercepts model predictions and sends telemetry.
- **Ingestion Service**: Authenticates and queues prediction batches in Redis.
- **Worker**: Computes SHAP explainability and vitals; persists to TimescaleDB.
- **API**: Serves vitals and SHAP history via REST endpoints.
- **Dashboard**: Visualizes model performance and explainability.

The operator supplies the registration API and ingestion endpoints, configures
the backing services, and manages upgrades and backups.

## License

GuardRailsAI project code is released under the [ISC license](LICENSE).
Bundled SDK dependencies retain their original licenses in
[THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt). The dashboard's JetBrains
Mono font retains its separate SIL Open Font License in the source checkout.
   


