-- Apply explicitly to a backed-up target database, never automatically on startup.
-- psql -X -v ON_ERROR_STOP=1 -f migrations/001_optional_vitals.sql
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
    IF to_regclass('public.model_vitals') IS NULL THEN
        RAISE EXCEPTION 'Prerequisite missing: public.model_vitals';
    END IF;
    IF (SELECT count(*) FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'model_vitals'
          AND column_name IN ('fairness', 'privacy')
          AND data_type = 'double precision') <> 2 THEN
        RAISE EXCEPTION 'Expected double precision fairness and privacy columns';
    END IF;
END $$;
ALTER TABLE public.model_vitals
    ALTER COLUMN fairness DROP NOT NULL,
    ALTER COLUMN privacy DROP NOT NULL;
COMMIT;
