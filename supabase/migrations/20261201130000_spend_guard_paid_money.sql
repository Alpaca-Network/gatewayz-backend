-- Spend guard: narrow what counts as "paid money" in spend_guard_account_usage
-- (first defined in 20261201120000_spend_guard.sql).
--
-- Before: paid = settled payments rows + subscription allowance grants
-- (credit_transactions subscription_renewal / _upgrade / _downgrade).
--
-- Allowance grants are not evidence of payment: the renewal ledger row
-- (src/db/users.py reset_subscription_allowance) records tier and allowance
-- amounts only, with no Stripe invoice id, and the tier-change row records a
-- subscription id but no paid invoice. A grant row can therefore not be tied
-- to money received, and ledger rows written by automated tests look exactly
-- like real ones. So:
--
-- After: paid = settled payments rows (Stripe and crypto) only, excluding rows
-- whose metadata description starts with 'Test' (written by automated tests).
-- No credit_transactions row counts as paid money.
--
-- Same signature and return type, so callers are unchanged. Idempotent
-- (CREATE OR REPLACE). Service role only (grants re-asserted below).
--
-- Down (manual): re-run section 4b of 20261201120000_spend_guard.sql.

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
      and coalesce(pm.metadata ->> 'description', '') not like 'Test%'
    group by pm.user_id
  )
  select a.uid,
         coalesce(c.charged_usd, 0)::numeric,
         coalesce(u.uncharged_usd, 0)::numeric,
         coalesce(u.uncharged_count, 0)::bigint,
         coalesce(c.shortfall_usd, 0)::numeric,
         coalesce(c.shortfall_count, 0)::bigint,
         coalesce(b.usage_before, 0)::numeric,
         coalesce(pp.paid, 0)::numeric
  from active a
  left join charged c on c.uid = a.uid
  left join uncharged u on u.uid = a.uid
  left join before_window b on b.uid = a.uid
  left join paid_payments pp on pp.uid = a.uid;
end;
$$;

revoke all on function public.spend_guard_account_usage(timestamptz, timestamptz)
  from public, anon, authenticated;
grant execute on function public.spend_guard_account_usage(timestamptz, timestamptz)
  to service_role;
