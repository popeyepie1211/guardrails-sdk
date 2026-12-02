-- Apply to a backed-up database with old workers stopped; no historical backfill.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$ BEGIN
    IF to_regclass('public.model_vitals') IS NULL
       OR to_regclass('public.governance_decisions') IS NULL THEN
        RAISE EXCEPTION 'Monitoring tables must exist before batch ledger migration';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS public.processed_batches (
    model_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
    committed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (model_id, batch_id)
);
-- Nonunique: compatible with Timescale hypertables; supports legacy replay checks.
CREATE INDEX IF NOT EXISTS idx_model_vitals_batch ON public.model_vitals(model_id, batch_id);
COMMIT;
