-- Provider accounts out of credit: admin "clear" + user "please top it up" pings.
--
-- 1. provider_budget_events.cleared_at (new column): set by
--    POST /admin/provider-outages/{provider}/clear once an admin has topped the
--    account up. A cleared row no longer counts as a current outage, and the next
--    failure for that provider starts a new incident (first_seen_at and
--    occurrences reset, cleared_at back to null).
-- 2. record_provider_budget_event (replaced, same signature): the reset rule above.
-- 3. clear_provider_budget_events(provider) (new): marks every open row of the
--    provider cleared and drops its "provider_out_of_credit" alert dedupe row in
--    spend_guard_alerts, so a fresh outage alerts at once. Returns rows cleared.
-- 4. provider_topup_requests (new): one row per user ping sent through
--    POST /v1/support/topup-request (no message text is stored; it goes in the
--    email only). claim_provider_topup_request() is the DB-backed rate limit:
--    1 per user per provider per window, N per user per day, atomic per user.
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE). Service role only.
--
-- Down (manual): drop function claim_provider_topup_request,
-- clear_provider_budget_events; drop table provider_topup_requests; restore
-- record_provider_budget_event from 20260916210000; drop column
-- provider_budget_events.cleared_at.

-- 1. cleared_at ---------------------------------------------------------------------

alter table public.provider_budget_events
  add column if not exists cleared_at timestamptz;

comment on column public.provider_budget_events.cleared_at is
  'Set when an admin cleared this outage (POST /admin/provider-outages/{provider}/clear). '
  'Null = open. The next failure for the provider starts a new incident and resets it.';

-- 2. record_provider_budget_event: a cleared row starts a new incident ---------------

create or replace function public.record_provider_budget_event(
    p_provider          text,
    p_reason            text,
    p_model             text default null,
    p_increment         bigint default 1,
    p_stale_after_hours int default 24
) returns void
language sql
set search_path = public, pg_temp
as $$
    insert into public.provider_budget_events (provider, reason, sample_model, occurrences)
    values (p_provider, p_reason, p_model, greatest(p_increment, 1))
    on conflict on constraint provider_budget_events_unique_per_reason do update
        set last_seen_at  = now(),
            first_seen_at = case
                when public.provider_budget_events.cleared_at is not null
                  or public.provider_budget_events.last_seen_at
                     < now() - make_interval(hours => greatest(p_stale_after_hours, 1))
                then now()
                else public.provider_budget_events.first_seen_at
            end,
            occurrences   = case
                when public.provider_budget_events.cleared_at is not null
                  or public.provider_budget_events.last_seen_at
                     < now() - make_interval(hours => greatest(p_stale_after_hours, 1))
                then greatest(p_increment, 1)
                else public.provider_budget_events.occurrences + greatest(p_increment, 1)
            end,
            sample_model  = coalesce(excluded.sample_model, public.provider_budget_events.sample_model),
            cleared_at    = null;
$$;

revoke all on function public.record_provider_budget_event(text, text, text, bigint, int)
  from public, anon, authenticated;
grant execute on function public.record_provider_budget_event(text, text, text, bigint, int)
  to service_role;

-- 3. clear_provider_budget_events ----------------------------------------------------

create or replace function public.clear_provider_budget_events(p_provider text)
returns integer
language plpgsql
set search_path = public, pg_temp
as $$
declare
  v_cleared integer;
begin
  update public.provider_budget_events
     set cleared_at = now()
   where provider = p_provider
     and cleared_at is null;
  get diagnostics v_cleared = row_count;

  -- Re-arm the admin alert for this provider (spend guard dedupe gate).
  if to_regclass('public.spend_guard_alerts') is not null then
    delete from public.spend_guard_alerts
     where kind = 'provider_out_of_credit'
       and subject = p_provider;
  end if;

  return v_cleared;
end;
$$;

revoke all on function public.clear_provider_budget_events(text)
  from public, anon, authenticated;
grant execute on function public.clear_provider_budget_events(text) to service_role;

-- 4. provider_topup_requests ---------------------------------------------------------

create table if not exists public.provider_topup_requests (
  id bigserial primary key,
  user_id bigint not null references public.users(id) on delete cascade,
  provider text not null check (char_length(provider) between 1 and 64),
  model text check (model is null or char_length(model) <= 200),
  provider_flagged boolean not null default false,
  email_sent boolean,
  created_at timestamptz not null default now()
);

create index if not exists idx_provider_topup_requests_user_created
  on public.provider_topup_requests (user_id, created_at desc);

comment on table public.provider_topup_requests is
  'User pings asking the team to top up a provider account (POST /v1/support/topup-request). '
  'Also the rate-limit ledger for that endpoint. No message text is stored.';

-- Atomic rate-limit-and-record. Returns one row:
--   status 'ok'             -> recorded, request_id set
--   status 'provider_limit' -> this user pinged this provider within the window
--   status 'daily_limit'    -> this user sent p_daily_limit pings in the last 24 hours
-- The per-user advisory lock makes two concurrent pings from one user count
-- against each other instead of both passing.
create or replace function public.claim_provider_topup_request(
  p_user_id bigint,
  p_provider text,
  p_model text default null,
  p_provider_flagged boolean default false,
  p_provider_window_seconds integer default 3600,
  p_daily_limit integer default 10
)
returns table (status text, request_id bigint)
language plpgsql
set search_path = public, pg_temp
as $$
declare
  v_id bigint;
begin
  perform pg_advisory_xact_lock(hashtext('provider_topup_requests:' || p_user_id::text));

  if (
    select count(*) from public.provider_topup_requests r
     where r.user_id = p_user_id
       and r.created_at > now() - interval '24 hours'
  ) >= greatest(coalesce(p_daily_limit, 0), 0) then
    return query select 'daily_limit'::text, null::bigint;
    return;
  end if;

  if exists (
    select 1 from public.provider_topup_requests r
     where r.user_id = p_user_id
       and r.provider = p_provider
       and r.created_at > now()
           - make_interval(secs => greatest(coalesce(p_provider_window_seconds, 0), 0))
  ) then
    return query select 'provider_limit'::text, null::bigint;
    return;
  end if;

  insert into public.provider_topup_requests (user_id, provider, model, provider_flagged)
  values (p_user_id, p_provider, p_model, coalesce(p_provider_flagged, false))
  returning id into v_id;

  return query select 'ok'::text, v_id;
end;
$$;

revoke all on function public.claim_provider_topup_request(
  bigint, text, text, boolean, integer, integer
) from public, anon, authenticated;
grant execute on function public.claim_provider_topup_request(
  bigint, text, text, boolean, integer, integer
) to service_role;

alter table public.provider_topup_requests enable row level security;
revoke all on public.provider_topup_requests from public, anon, authenticated;
grant all on public.provider_topup_requests to service_role;
grant usage, select on sequence public.provider_topup_requests_id_seq to service_role;

notify pgrst, 'reload schema';
