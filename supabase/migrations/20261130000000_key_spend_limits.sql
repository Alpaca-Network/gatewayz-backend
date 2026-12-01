-- Migration: per-API-key dollar spending caps
--
-- A key's only limit so far was max_requests (a request count). This adds a
-- dollar cap per key: spend_limit_usd over spend_limit_period. Enforcement is
-- in the app (src/services/billing/key_spend_limit.py): a capped key is
-- refused with 402 key_spend_limit_reached once its spend in the period
-- reaches the cap.
--
-- Spend source: the billing ledger. Every paid charge is an api_usage row in
-- credit_transactions written by deduct_credits (atomic_deduct_credits /
-- charge_with_debt / legacy path), and deduct_credits now stamps the charging
-- key's id into metadata.api_key_id. chat_completion_requests and
-- usage_records are analytics rows written best-effort (skipped for unknown
-- models and validator keys, pruned by retention), so they are not used.
--
-- Safe on live tables:
--   * ADD COLUMN ... NULL / with a constant DEFAULT is metadata-only on PG 11+
--     (no table rewrite). Existing keys get NULL (no cap) and 'monthly'.
--   * The CHECK constraints are added NOT VALID, then validated: validation
--     takes only a SHARE UPDATE EXCLUSIVE lock and every existing row passes
--     (spend_limit_usd is NULL, period is the default).
--   * The index is partial (api_usage rows that carry a key id), so it starts
--     empty for historical rows. credit_transactions is small (~150k rows at
--     20260929000000); the build holds a SHARE lock for about a second.
-- Idempotent: IF NOT EXISTS / DROP ... IF EXISTS / CREATE OR REPLACE.

ALTER TABLE public.api_keys_new
    ADD COLUMN IF NOT EXISTS spend_limit_usd numeric(12,4) NULL,
    ADD COLUMN IF NOT EXISTS spend_limit_period text NOT NULL DEFAULT 'monthly';

COMMENT ON COLUMN public.api_keys_new.spend_limit_usd IS
'Dollar spending cap for this key over spend_limit_period. NULL = no cap.';
COMMENT ON COLUMN public.api_keys_new.spend_limit_period IS
'Window for spend_limit_usd: daily (UTC day), monthly (UTC calendar month) or total.';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'api_keys_new_spend_limit_usd_positive'
          AND conrelid = 'public.api_keys_new'::regclass
    ) THEN
        ALTER TABLE public.api_keys_new
            ADD CONSTRAINT api_keys_new_spend_limit_usd_positive
            CHECK (spend_limit_usd IS NULL OR spend_limit_usd > 0) NOT VALID;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'api_keys_new_spend_limit_period_valid'
          AND conrelid = 'public.api_keys_new'::regclass
    ) THEN
        ALTER TABLE public.api_keys_new
            ADD CONSTRAINT api_keys_new_spend_limit_period_valid
            CHECK (spend_limit_period IN ('daily', 'monthly', 'total')) NOT VALID;
    END IF;
END $$;

ALTER TABLE public.api_keys_new VALIDATE CONSTRAINT api_keys_new_spend_limit_usd_positive;
ALTER TABLE public.api_keys_new VALIDATE CONSTRAINT api_keys_new_spend_limit_period_valid;

-- Per-key spend lookups: api_usage rows by the key id deduct_credits stamps
-- into metadata, newest window first.
CREATE INDEX IF NOT EXISTS idx_credit_transactions_api_key_spend
    ON public.credit_transactions ((metadata->>'api_key_id'), created_at)
    WHERE transaction_type = 'api_usage' AND (metadata->>'api_key_id') IS NOT NULL;

-- Spend of one key since p_since (NULL = all time): one aggregate, no
-- PostgREST 1000-row cap. Same sign convention and exclusions as
-- get_daily_usage_total (20260929000000): charges are negative amounts,
-- returned positive; refunds are not netted off.
CREATE OR REPLACE FUNCTION public.get_api_key_spend_total(
    p_api_key_id BIGINT,
    p_since      TIMESTAMPTZ
)
RETURNS NUMERIC
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = public
AS $$
    SELECT COALESCE(SUM(-amount), 0)
    FROM credit_transactions
    WHERE transaction_type = 'api_usage'
      AND (metadata->>'api_key_id') IS NOT NULL
      AND (metadata->>'api_key_id') = p_api_key_id::text
      AND (p_since IS NULL OR created_at >= p_since)
      AND amount < 0;
$$;

REVOKE ALL ON FUNCTION public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ) FROM anon;
REVOKE ALL ON FUNCTION public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ) FROM authenticated;
GRANT EXECUTE ON FUNCTION public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ) TO service_role;

COMMENT ON FUNCTION public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ) IS
'Sum of API usage charged to one API key (credit_transactions api_usage rows whose metadata.api_key_id is the key) since p_since, or all time when p_since is NULL.';

-- DOWN (manual):
-- DROP FUNCTION IF EXISTS public.get_api_key_spend_total(BIGINT, TIMESTAMPTZ);
-- DROP INDEX IF EXISTS public.idx_credit_transactions_api_key_spend;
-- ALTER TABLE public.api_keys_new
--     DROP CONSTRAINT IF EXISTS api_keys_new_spend_limit_period_valid,
--     DROP CONSTRAINT IF EXISTS api_keys_new_spend_limit_usd_positive,
--     DROP COLUMN IF EXISTS spend_limit_period,
--     DROP COLUMN IF EXISTS spend_limit_usd;
