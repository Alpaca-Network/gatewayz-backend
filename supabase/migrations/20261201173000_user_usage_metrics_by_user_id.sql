-- Migration: per-user usage metrics keyed by user_id, not the plaintext key.
--
-- GET /user/monitor called get_user_usage_metrics(user_api_key text), which
-- matched usage rows on the plaintext API key. That function was never in
-- supabase/migrations (it was created by hand) and its input is exactly what
-- 20261201173100_null_plaintext_api_keys.sql removes from the database.
-- usage_records.api_key itself was already dropped by
-- 20260910190000_drop_usage_records_api_key.sql.
--
-- The app now resolves the presented key to a user id by key_hash
-- (src/db/api_key_lookup.py) and calls this function with that id. It returns
-- one row with the same columns src/db/users.py:get_user_usage_metrics reads.
-- "today" and "this month" are UTC calendar boundaries.
--
-- The old text-keyed function is dropped (every overload by that name): the
-- app no longer calls it and nothing else in the schema does.
--
-- Idempotent: CREATE OR REPLACE / DROP ... IF EXISTS.

CREATE OR REPLACE FUNCTION public.get_user_usage_metrics_by_user_id(p_user_id bigint)
RETURNS TABLE (
    total_requests bigint,
    total_tokens bigint,
    total_cost numeric,
    requests_today bigint,
    tokens_today bigint,
    cost_today numeric,
    requests_this_month bigint,
    tokens_this_month bigint,
    cost_this_month numeric,
    average_tokens_per_request numeric,
    most_used_model text,
    last_request_time timestamptz
)
LANGUAGE sql
STABLE
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
    -- An aggregate without GROUP BY always returns exactly one row, so a user
    -- with no usage gets zeros, a NULL model and a NULL last_request_time.
    SELECT
        count(*)::bigint,
        COALESCE(sum(r.tokens_used), 0)::bigint,
        COALESCE(sum(r.cost), 0)::numeric,
        count(*) FILTER (WHERE r."timestamp" >= d.day_start)::bigint,
        COALESCE(sum(r.tokens_used) FILTER (WHERE r."timestamp" >= d.day_start), 0)::bigint,
        COALESCE(sum(r.cost) FILTER (WHERE r."timestamp" >= d.day_start), 0)::numeric,
        count(*) FILTER (WHERE r."timestamp" >= d.month_start)::bigint,
        COALESCE(sum(r.tokens_used) FILTER (WHERE r."timestamp" >= d.month_start), 0)::bigint,
        COALESCE(sum(r.cost) FILTER (WHERE r."timestamp" >= d.month_start), 0)::numeric,
        COALESCE(round(avg(r.tokens_used)::numeric, 2), 0)::numeric,
        (
            SELECT m.model
            FROM public.usage_records m
            WHERE m.user_id = p_user_id
            GROUP BY m.model
            ORDER BY count(*) DESC, m.model
            LIMIT 1
        ),
        max(r."timestamp")
    FROM public.usage_records r
    CROSS JOIN LATERAL (
        SELECT
            date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS day_start,
            date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS month_start
    ) d
    WHERE r.user_id = p_user_id;
$$;

COMMENT ON FUNCTION public.get_user_usage_metrics_by_user_id(bigint) IS
'Usage totals for one user from usage_records (all keys), UTC day/month windows. '
'Replaces get_user_usage_metrics(user_api_key text), which matched the plaintext key.';

REVOKE ALL ON FUNCTION public.get_user_usage_metrics_by_user_id(bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.get_user_usage_metrics_by_user_id(bigint) FROM anon, authenticated;
GRANT EXECUTE ON FUNCTION public.get_user_usage_metrics_by_user_id(bigint) TO service_role;

-- Drop the plaintext-keyed function, whatever its exact signature was.
DO $$
DECLARE
    fn regprocedure;
BEGIN
    FOR fn IN
        SELECT p.oid::regprocedure
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = 'get_user_usage_metrics'
    LOOP
        EXECUTE format('DROP FUNCTION %s', fn);
    END LOOP;
END $$;
