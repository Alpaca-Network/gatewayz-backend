-- Stage 3 of 3: remove every plaintext API key from the database, and keep
-- them out.
--
-- Promoted from supabase/staged-migrations/20261127150100_null_plaintext_api_keys.sql
-- after the stage-2 runbook was done: hash lookups deployed
-- (20261127150000_api_key_hash_lookup.sql), API_KEY_PLAINTEXT_FALLBACK=false
-- in production with auth working, and the app no longer reads or writes the
-- plaintext columns at all (the fallback code is removed in the same PR).
-- Runs after 20261201173000, which replaced the last SQL function keyed by the
-- plaintext key (get_user_usage_metrics).
--
-- Irreversible: the plaintext copies are gone afterwards. Keys keep working
-- through key_hash, and owners can still recover them from encrypted_key.
--
-- What it does, in one transaction (supabase db push wraps each file):
--   1. Refuses to run if a key would become unusable or unrecoverable.
--   2. NULLs api_keys_new.api_key and users.api_key; NULLs any rate_limit_usage
--      api_key that is not a 'hash:' placeholder; redacts the same in
--      rate_limit_alerts (api_key is NOT NULL there).
--   3. Drops search_user_by_api_key(text), which matched users by plaintext.
--   4. Adds CHECK constraints so no write can store a plaintext key again:
--        api_keys_new.api_key IS NULL
--        users.api_key IS NULL
--        rate_limit_usage.api_key IS NULL or a 'hash:' placeholder
--        rate_limit_alerts.api_key is a 'hash:' placeholder or 'redacted'
--      A regression that writes a key now fails loudly (23514) instead of
--      silently storing it.
--
-- The columns stay (nullable) so a still-running older app build that selects
-- them keeps working during the deploy; dropping them is a later cleanup.
--
-- Idempotent: safe to re-run (the SQL tests re-run it to exercise step 1).

-- 1) Preconditions ---------------------------------------------------------
DO $$
DECLARE
    missing_hash bigint;
    orphan_legacy bigint;
BEGIN
    SELECT count(*) INTO missing_hash
    FROM public.api_keys_new
    WHERE key_hash IS NULL OR encrypted_key IS NULL;
    IF missing_hash > 0 THEN
        RAISE EXCEPTION
            '% api_keys_new rows lack key_hash/encrypted_key; rerun the backfill first',
            missing_hash;
    END IF;

    -- Legacy users.api_key values that were never copied into api_keys_new
    -- would stop authenticating. Migrate or deliberately revoke them first.
    SELECT count(*) INTO orphan_legacy
    FROM public.users u
    WHERE u.api_key IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM public.api_keys_new k WHERE k.api_key = u.api_key);
    IF orphan_legacy > 0 THEN
        RAISE EXCEPTION
            '% users.api_key values have no api_keys_new row; migrate or revoke them first',
            orphan_legacy;
    END IF;
END $$;

-- 2) Null / redact the plaintext copies --------------------------------------
ALTER TABLE public.api_keys_new ALTER COLUMN api_key DROP NOT NULL;
ALTER TABLE public.rate_limit_usage ALTER COLUMN api_key DROP NOT NULL;

UPDATE public.api_keys_new SET api_key = NULL WHERE api_key IS NOT NULL;

UPDATE public.users SET api_key = NULL WHERE api_key IS NOT NULL;

UPDATE public.rate_limit_usage
SET api_key = NULL
WHERE api_key IS NOT NULL AND api_key NOT LIKE 'hash:%';

DO $$
BEGIN
    IF to_regclass('public.rate_limit_alerts') IS NOT NULL THEN
        UPDATE public.rate_limit_alerts
        SET api_key = 'redacted'
        WHERE api_key NOT LIKE 'hash:%' AND api_key <> 'redacted';
    END IF;
END $$;

-- 3) Functions that matched on the plaintext key -----------------------------
DROP FUNCTION IF EXISTS public.search_user_by_api_key(TEXT);

-- 4) Guards: plaintext can never be written again ----------------------------
ALTER TABLE public.api_keys_new DROP CONSTRAINT IF EXISTS api_keys_new_api_key_must_be_null;
ALTER TABLE public.api_keys_new
    ADD CONSTRAINT api_keys_new_api_key_must_be_null CHECK (api_key IS NULL);

ALTER TABLE public.users DROP CONSTRAINT IF EXISTS users_api_key_must_be_null;
ALTER TABLE public.users
    ADD CONSTRAINT users_api_key_must_be_null CHECK (api_key IS NULL);

ALTER TABLE public.rate_limit_usage DROP CONSTRAINT IF EXISTS rate_limit_usage_api_key_no_plaintext;
ALTER TABLE public.rate_limit_usage
    ADD CONSTRAINT rate_limit_usage_api_key_no_plaintext
    CHECK (api_key IS NULL OR api_key LIKE 'hash:%');

DO $$
BEGIN
    IF to_regclass('public.rate_limit_alerts') IS NOT NULL THEN
        ALTER TABLE public.rate_limit_alerts
            DROP CONSTRAINT IF EXISTS rate_limit_alerts_api_key_no_plaintext;
        ALTER TABLE public.rate_limit_alerts
            ADD CONSTRAINT rate_limit_alerts_api_key_no_plaintext
            CHECK (api_key LIKE 'hash:%' OR api_key = 'redacted');
    END IF;
END $$;

COMMENT ON COLUMN public.api_keys_new.api_key IS
'Always NULL (CHECK api_keys_new_api_key_must_be_null). Keys are stored as '
'key_hash + encrypted_key + last4; look them up by key_hash.';
COMMENT ON COLUMN public.users.api_key IS
'Always NULL (CHECK users_api_key_must_be_null). Keys live in api_keys_new.';
