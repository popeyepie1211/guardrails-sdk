# Guardrail AI operator runbook

The SDK and CLI run in the developer's project. The operator runs the
registration/read API, ingestion service, worker, and dashboard.

## Install and start

Use Python 3.12.10 for the verified scikit-learn 1.6.1 artifact runtime and Node.js
24 for the verified build and services. Vite requires Node.js 20.19+ on 20.x or
22.12+ on the newer release lines. Provision PostgreSQL 15 with TimescaleDB and
Redis 7 for the verified stack. The worker needs Redis 6.2+ for BLMOVE.
The verified Python runtime pins OpenTelemetry API to `1.46.1` in
`requirements.txt` and `pyproject.toml` for FastAPI request handling.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
npm ci
npm --prefix guardrail-dashboard ci
```

Inject credentials and artifact storage settings from the operator's secret
store using the [server configuration example](README.md#trusted-operator-boundary-and-server-configuration).
The API and worker need access to the same artifact paths. The API and ingestion
service use the same existing key pepper. Only trusted operators and the API
need the registration token. Set an explicit ingestion endpoint in the SDK and
use HTTPS outside loopback development.

1. Start PostgreSQL and Redis with loopback-only host publication for local use.
   Keep Redis data in a persistent volume with an explicit persistence policy
   and `maxmemory-policy noeviction`. For a new database, run
   `.venv\Scripts\python.exe setup_database.py`. Upgrade an existing database
   using the reviewed procedure below.
2. Start the API with
   `.venv\Scripts\python.exe -m uvicorn dbapi:app --host 127.0.0.1 --port 8002`.
3. Start ingestion with `npm run start:ingestion` and the worker with
   `.venv\Scripts\python.exe worker_auditor.py`. Ingestion binds to
   `127.0.0.1` by default. Set `INGESTION_HOST` explicitly if your self-hosted
   deployment needs another interface. Run one worker per deployment.
4. Start the local dashboard with
   `npm --prefix guardrail-dashboard run dev -- --host 127.0.0.1 --port 5173 --strictPort`.
   The local Vite proxy forwards `/api` to `127.0.0.1:8002`.
5. Follow the [CLI registration steps](README.md#register-a-model) in the
   developer project. Keep the telemetry key in the application's secret store
   and await `flush()` or `shutdown()` when verifying delivery.
6. Check `/health` on both services. Ingestion HTTP 201 confirms Redis queued
   the authenticated batch. Check persistence in `/api/vitals/latest`,
   `/api/vitals/history` and `/api/governance/latest` using the `model_id`
   query parameter. Check the selected model, WDAG, and report in the dashboard.
   Connect SDK provides the selected model's template. Help explains evidence
   and stale-data states.

Build with `npm run build` and inspect the package with
`npm pack --dry-run --json`. Use `npm pack --pack-destination <temporary-directory>`
and install that archive in a separate npm project to verify local consumption.

## Offline baseline preparation

Use the root `baseline_initializer.py` with `--skip_db_upsert` and
`--output_dir` pointing to a fresh offline directory. See its `--help`
for feature columns, trusted artifact, and SHAP background arguments. The
similarly named `guardrail_ai/core/baseline_initializer.py` is a simplified
legacy demonstration. Use the production initializer for release evidence.

Record model, reference and background hashes, fitted preprocessing, feature
and prediction representation, window grouping, runtime and metric semantics.
Compare the SHAP contract between reference windows and live batches.
Permutation-based SHAP measurements can vary between independent calculations
with identical fitted artifacts and reference inputs. Restoring a reviewed
baseline preserves that calibration. Live SHAP measurements still use
permutation sampling. Deterministic reproducibility and calibration uncertainty
remain follow-up work. Keep reference data and generated distributions private.
The release gate requires certified candidates for all three evaluation models.

Baseline JSON retains numerical reference observations in source row order.
Values at the same array position can preserve relationships between features.
Treat these files as restricted operational data. Verify dataset-use permission
and the storage directory's access controls before copying a baseline. Give
access only to the authorised operator or service identity that needs the file.
Keep baseline JSON and raw inputs out of Git, npm packages, shared storage,
and logs. Store aggregate results, provenance hashes, and reproducibility notes
separately. Verify copied baselines by SHA-256 before operator use.

## Controlled Task 8 upgrade and rollback

1. Capture the deployed application revision, dependencies, model IDs and
   versions, artifact hashes, and backup/restore locations. Securely back up the
   database and separately export each target model's entire `model_baselines`
   row. Retain original inference, vitals, SHAP and governance history. Verify
   restoration in an isolated database.
2. Pause producers and registrations. Drain with the compatible worker or
   preserve pending, in-flight and dead-letter claims for explicit
   reconciliation. Record queue counts and identities before stopping worker
   and ingestion. Keep Redis and database scoped to this deployment.
3. Apply `migrations/001_optional_vitals.sql`, then
   `migrations/002_batch_processing.sql` to the verified deployment DSN using
   `psql -X -v ON_ERROR_STOP=1 -f <migration>`. Both migrations are transactional
   and idempotent. Check fairness/privacy nullability and the processed-batch
   ledger and index. Follow the [queue upgrade contract](README.md#recoverable-telemetry-processing)
   when reconciling existing batch identities or legacy per-model copies.
4. Compare the approved candidate with the saved row and verify the unchanged
   artifact hashes. Prepare deployment-specific artifact and background paths
   in the proposed metadata. Keep the model ID and model version.
   Use the guarded administrative update below because registration is
   insert-only. Require one returned row. Verify model, API-key, artifact and
   history preservation before committing. Roll back if validation fails.
5. Start the matching API, ingestion and worker. Restarting clears in-memory
   model and SHAP configuration. A changed runtime signature invalidates
   incompatible threshold and recovery checkpoints. Verify fresh authenticated
   telemetry for every deployed model, committed vitals, SHAP and governance,
   queue reconciliation, and model-scoped dashboard reads before resuming
   producers. Models keep their IDs, so history may show observations from
   different baseline revisions together.
6. If rollback is required, quiesce and reconcile again. Restore the saved
   baseline and metadata with the same guarded update, comparing against the
   just-deployed row. Restore the matching application and scientific runtime
   together. Preserve the additive schema, ledger, accepted claims and history
   while replays or optional-vital rows depend on them. Restart one compatible
   worker and re-run authenticated telemetry checks.

Run both statements in one transaction with bound database-driver parameters.

```sql
SELECT pg_advisory_xact_lock(hashtextextended(%s, 0));

UPDATE model_baselines
SET baseline = %s::jsonb, metadata = %s::jsonb, updated_at = now()
WHERE model_id = %s AND version = %s
  AND baseline = %s::jsonb AND metadata = %s::jsonb
RETURNING model_id, version;
```

Bind the target model ID for the lock. For the update, bind the approved
baseline and metadata, target model and version, then the backed-up baseline
and metadata. If the snapshot has changed, review the new state before retrying.
