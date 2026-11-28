-- Revoke anon / authenticated table privileges on internal tables and replace
-- the self-referencing admin_users RLS policies.
--
-- Why: 20251126165648_remote_schema.sql re-granted ALL on several tables to
-- "anon" and "authenticated" (the roles behind the publishable key that ships
-- in browsers). RLS was the only thing keeping rows hidden. Nothing outside
-- the service role needs these tables:
--   * gatewayz-backend talks to Supabase only with the service/secret key
--     (src/config/supabase_config.py, SUPABASE_KEY = sb_secret_...).
--   * gatewayz-admin reads/writes admin_users only through its server-only
--     service-role client (src/lib/server/supabase-admin.ts).
--   * gatewayz-beta-landing writes contact_submissions and rate_limit_events
--     only from the send-contact-email edge function, with
--     SUPABASE_SERVICE_ROLE_KEY. The browser only invokes the function.
--   * gatewayz-frontend has no Supabase client at all.
-- service_role bypasses RLS and keeps its explicit grants, so the backend, the
-- admin app and the edge function are unaffected.
--
-- admin_users: the four "Superadmins can ..." policies (20251126165648, lines
-- ~1492-1535) query admin_users from inside an admin_users policy, which
-- Postgres rejects with 42P17 "infinite recursion detected in policy". They
-- never worked for any non-service role. They are replaced with no policy at
-- all: with RLS enabled and no policy, every role except service_role (which
-- bypasses RLS) is denied. Superadmin management already happens in the admin
-- app through the service role.
--
-- Scope (each table is skipped if it does not exist, because
-- contact_submissions and rate_limit_events are created by the beta-landing
-- project's own migrations, not this chain):
--   admin_users, contact_submissions, coupons, referrals, chat_sessions,
--   chat_messages, rate_limit_events
--
-- Policies on these tables that apply to any role other than service_role are
-- dropped as well, so a future re-grant cannot silently re-expose rows.
--
-- Rollback (only if something unexpected needs anon/authenticated access):
--   GRANT SELECT ON public.<table> TO authenticated;  -- plus a correct policy

DO $block$
DECLARE
    t text;
    tbl regclass;
    seq regclass;
    pol record;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'admin_users',
        'contact_submissions',
        'coupons',
        'referrals',
        'chat_sessions',
        'chat_messages',
        'rate_limit_events'
    ]
    LOOP
        tbl := to_regclass(format('public.%I', t));
        IF tbl IS NULL THEN
            RAISE NOTICE 'Table public.% does not exist, skipping', t;
            CONTINUE;
        END IF;

        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('REVOKE ALL ON public.%I FROM anon, authenticated', t);
        EXECUTE format('GRANT ALL ON public.%I TO service_role', t);

        -- Sequences owned by the table's columns (serial / identity).
        FOR seq IN
            SELECT s.oid::regclass
              FROM pg_class s
              JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i')
             WHERE s.relkind = 'S' AND d.refobjid = tbl
        LOOP
            EXECUTE format('REVOKE ALL ON SEQUENCE %s FROM anon, authenticated', seq);
            EXECUTE format('GRANT ALL ON SEQUENCE %s TO service_role', seq);
        END LOOP;

        -- Drop every policy that targets a role other than service_role
        -- (public, anon, authenticated, ...). This includes the recursive
        -- admin_users policies.
        FOR pol IN
            SELECT policyname
              FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename = t
               AND roles <> ARRAY['service_role']::name[]
        LOOP
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', pol.policyname, t);
            RAISE NOTICE 'Dropped policy %.%', t, pol.policyname;
        END LOOP;
    END LOOP;
END;
$block$;
