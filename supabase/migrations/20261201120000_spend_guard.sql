-- Spend guard (src/services/spend_guard/): compares what upstream providers
-- report as spent with what Gatewayz recorded, and flags accounts whose model
-- usage is not backed by money paid. Read-only on billing data: nothing here
-- changes balances, prices or requests.
--
-- 1. spend_guard_alerts (new): one row per (kind, subject) with the time the
--    last alert went out. spend_guard_claim_alert() is the dedupe gate: it
--    returns true for exactly one caller per cooldown window, across every
--    API replica.
-- 2. spend_guard_state (new): the latest reconciliation snapshot per scope
--    (one per provider, one for accounts), read by GET /admin/spend-guard.
-- 3. spend_guard_provider_recorded_cost (new): Gatewayz-recorded cost per
--    served provider (chat_completion_requests -> models -> providers.slug)
--    for a time window.
-- 4. spend_guard_account_usage (new): per-account usage in a window (ledger
--    charges, served requests with no matching charge, unbilled shortfalls)
--    next to lifetime paid money and usage before the window.
-- 5. chat_completion_requests.request_id: added only when missing (fresh
--    databases built from these migrations); production already has it. The
--    check runs first so a hot table is never locked when nothing changes.
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE). Service role only.
--
-- Down (manual): drop function spend_guard_account_usage,
-- spend_guard_provider_recorded_cost, spend_guard_claim_alert; drop table
-- spend_guard_state, spend_guard_alerts.

-- 1. spend_guard_alerts ----------------------------------------------------------

create table if not exists public.spend_guard_alerts (
  kind text not null check (kind ~ '^[a-z_]{1,64}$'),
  subject text not null check (char_length(subject) between 1 and 128),
  last_sent_at timestamptz not null default now(),
  last_amount_usd numeric(20, 6),
  sent_count integer not null default 1,
  primary key (kind, subject)
);

comment on table public.spend_guard_alerts is
  'Spend guard alert dedupe: last time an alert of this kind went out for this provider/account.';

-- 2. spend_guard_state -----------------------------------------------------------

create table if not exists public.spend_guard_state (
  scope text primary key check (char_length(scope) between 1 and 128),
  payload jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);

comment on table public.spend_guard_state is
  'Latest spend guard snapshot per scope (provider:<slug>, accounts).';

-- 3. Claim an alert slot -------------------------------------------------------------

-- True when the caller may send the alert now: no alert of this (kind, subject)
-- went out in the last p_cooldown_seconds. The row lock taken by ON CONFLICT
-- makes concurrent claims from several replicas return true at most once.
create or replace function public.spend_guard_claim_alert(
  p_kind text,
  p_subject text,
  p_cooldown_seconds integer,
  p_amount_usd numeric default null
)
returns boolean
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_claimed boolean;
begin
  insert into public.spend_guard_alerts as a (kind, subject, last_sent_at, last_amount_usd)
  values (p_kind, p_subject, now(), p_amount_usd)
  on conflict (kind, subject) do update
    set last_sent_at = now(),
        last_amount_usd = excluded.last_amount_usd,
        sent_count = a.sent_count + 1
    where a.last_sent_at <= now() - make_interval(secs => greatest(coalesce(p_cooldown_seconds, 0), 0))
  returning true into v_claimed;
  return coalesce(v_claimed, false);
end;
$$;

-- 5. chat_completion_requests.request_id (before the functions that read it) -----

do $$
begin
  if exists (
    select 1 from information_schema.tables
    where table_schema = 'public' and table_name = 'chat_completion_requests'
  ) and not exists (
    select 1 from information_schema.columns
    where table_schema = 'public' and table_name = 'chat_completion_requests'
      and column_name = 'request_id'
  ) then
    alter table public.chat_completion_requests add column request_id text;
  end if;
end;
$$;

-- 4a. Gatewayz-recorded cost per provider ---------------------------------------------

-- cost_usd is the amount billed to the customer (provider cost times
-- PRICING_MARKUP); the caller converts it to provider cost.
create or replace function public.spend_guard_provider_recorded_cost(
  p_start timestamptz,
  p_end timestamptz
)
returns table (provider_slug text, recorded_usd numeric, requests bigint)
language plpgsql
stable
security definer
set search_path = public, pg_temp
as $$
begin
  return query
  select p.slug::text,
         coalesce(sum(r.cost_usd), 0)::numeric,
         count(*)::bigint
  from public.chat_completion_requests r
  join public.models m on m.id = r.model_id
  join public.providers p on p.id = m.provider_id
  where r.created_at >= p_start
    and r.created_at < p_end
    and coalesce(r.cost_usd, 0) > 0
  group by p.slug;
end;
$$;

-- 4b. Per-account usage against paid money ---------------------------------------------

-- Accounts with usage in [p_start, p_end):
--   charged_usd          api_usage ledger charges in the window
--   uncharged_served_usd completed requests with a cost and no api_usage row
--                        sharing their request_id (charge window widened by
--                        an hour each side for late or early ledger writes)
--   shortfall_usd        unbilled part of charges that drained the balance
--                        (metadata.balance_drained / unbilled_usd)
--   usage_before_usd     api_usage charges before p_start (lifetime)
--   paid_usd             completed/succeeded/paid payments rows (Stripe and
--                        crypto) plus subscription allowance grants (written
--                        only after a paid Stripe invoice), lifetime
create or replace function public.spend_guard_account_usage(
  p_start timestamptz,
  p_end timestamptz
)
returns table (
  user_id bigint,
  charged_usd numeric,
  uncharged_served_usd numeric,
  uncharged_served_count bigint,
  shortfall_usd numeric,
  shortfall_count bigint,
  usage_before_usd numeric,
  paid_usd numeric
)
language plpgsql
stable
security definer
set search_path = public, pg_temp
as $$
begin
  return query
  with window_charges as (
    select ct.user_id::bigint as uid,
           ct.request_id::text as rid,
           -ct.amount as charged,
           case when ct.metadata ->> 'balance_drained' = 'true'
                then coalesce((ct.metadata ->> 'unbilled_usd')::numeric, 0)
                else 0 end as unbilled,
           (ct.metadata ->> 'balance_drained' = 'true') as drained,
           ct.created_at
    from public.credit_transactions ct
    where ct.transaction_type = 'api_usage'
      and ct.created_at >= p_start - interval '1 hour'
      and ct.created_at < p_end + interval '1 hour'
  ),
  charged as (
    select wc.uid,
           sum(wc.charged) as charged_usd,
           sum(wc.unbilled) as shortfall_usd,
           count(*) filter (where wc.drained) as shortfall_count
    from window_charges wc
    where wc.created_at >= p_start and wc.created_at < p_end
    group by wc.uid
  ),
  uncharged as (
    select r.user_id::bigint as uid,
           sum(r.cost_usd) as uncharged_usd,
           count(*) as uncharged_count
    from public.chat_completion_requests r
    where r.created_at >= p_start
      and r.created_at < p_end
      and r.user_id is not null
      and r.status = 'completed'
      and coalesce(r.cost_usd, 0) > 0
      and not exists (
        select 1 from window_charges wc
        where wc.rid is not null and wc.rid = r.request_id::text
      )
    group by r.user_id
  ),
  active as (
    select c.uid from charged c
    union
    select u.uid from uncharged u
  ),
  before_window as (
    select ct.user_id::bigint as uid, sum(-ct.amount) as usage_before
    from public.credit_transactions ct
    join active a on a.uid = ct.user_id
    where ct.transaction_type = 'api_usage'
      and ct.created_at < p_start
    group by ct.user_id
  ),
  paid_payments as (
    select pm.user_id::bigint as uid, sum(pm.amount_usd) as paid
    from public.payments pm
    join active a on a.uid = pm.user_id
    where lower(pm.status) in ('completed', 'succeeded', 'paid')
    group by pm.user_id
  ),
  paid_subscriptions as (
    select ct.user_id::bigint as uid, sum(ct.amount) as paid
    from public.credit_transactions ct
    join active a on a.uid = ct.user_id
    where ct.transaction_type in (
        'subscription_renewal', 'subscription_upgrade', 'subscription_downgrade'
      )
      and ct.amount > 0
    group by ct.user_id
  )
  select a.uid,
         coalesce(c.charged_usd, 0)::numeric,
         coalesce(u.uncharged_usd, 0)::numeric,
         coalesce(u.uncharged_count, 0)::bigint,
         coalesce(c.shortfall_usd, 0)::numeric,
         coalesce(c.shortfall_count, 0)::bigint,
         coalesce(b.usage_before, 0)::numeric,
         (coalesce(pp.paid, 0) + coalesce(ps.paid, 0))::numeric
  from active a
  left join charged c on c.uid = a.uid
  left join uncharged u on u.uid = a.uid
  left join before_window b on b.uid = a.uid
  left join paid_payments pp on pp.uid = a.uid
  left join paid_subscriptions ps on ps.uid = a.uid;
end;
$$;

-- 6. Grants and row-level security: service_role only. ----------------------------

revoke all on function public.spend_guard_claim_alert(text, text, integer, numeric)
  from public, anon, authenticated;
grant execute on function public.spend_guard_claim_alert(text, text, integer, numeric)
  to service_role;

revoke all on function public.spend_guard_provider_recorded_cost(timestamptz, timestamptz)
  from public, anon, authenticated;
grant execute on function public.spend_guard_provider_recorded_cost(timestamptz, timestamptz)
  to service_role;

revoke all on function public.spend_guard_account_usage(timestamptz, timestamptz)
  from public, anon, authenticated;
grant execute on function public.spend_guard_account_usage(timestamptz, timestamptz)
  to service_role;

alter table public.spend_guard_alerts enable row level security;
revoke all on public.spend_guard_alerts from public, anon, authenticated;
grant all on public.spend_guard_alerts to service_role;

alter table public.spend_guard_state enable row level security;
revoke all on public.spend_guard_state from public, anon, authenticated;
grant all on public.spend_guard_state to service_role;
