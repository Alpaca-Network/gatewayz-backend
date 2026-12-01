-- Spend guard kill switch: per-provider emergency stop
-- (src/services/spend_guard/kill_switch.py, emergency_stop.py).
--
-- 1. spend_guard_provider_stops (new): one row per provider. While
--    active = true, Gatewayz refuses to use its own key for that provider
--    (HTTP 503 provider_disabled). Set by the kill switch, cleared only by an
--    admin (POST /admin/spend-guard/provider-stops/{provider}/clear).
-- 2. spend_guard_engage_provider_stop(): the atomic gate. Returns
--    'engaged' for exactly one caller (across API replicas) when the stop
--    goes from inactive to active, 'already_active' when it is already on,
--    and 'rearm_hold' when an admin cleared it less than the re-arm period
--    ago. Only the 'engaged' caller disables the provider key and alerts, so
--    the switch acts once and never loops.
-- 3. spend_guard_clear_provider_stop(): admin clear, with a re-arm hold.
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE). Service role only.
--
-- Down (manual): drop function spend_guard_clear_provider_stop,
-- spend_guard_engage_provider_stop; drop table spend_guard_provider_stops.

create table if not exists public.spend_guard_provider_stops (
  provider text primary key check (provider ~ '^[a-z0-9][a-z0-9_.-]{0,63}$'),
  active boolean not null default true,
  trigger_kind text check (trigger_kind is null or trigger_kind ~ '^[a-z_]{1,64}$'),
  amount_usd numeric(20, 6),
  details jsonb not null default '{}'::jsonb,
  outcome jsonb not null default '{}'::jsonb,
  engaged_at timestamptz,
  engage_count integer not null default 0,
  cleared_at timestamptz,
  cleared_by text check (cleared_by is null or char_length(cleared_by) <= 256),
  rearm_at timestamptz,
  updated_at timestamptz not null default now()
);

comment on table public.spend_guard_provider_stops is
  'Spend guard emergency stop per provider: while active, Gatewayz does not use its own key '
  'for that provider. Set by the kill switch, cleared by an admin.';

create or replace function public.spend_guard_engage_provider_stop(
  p_provider text,
  p_trigger_kind text,
  p_amount_usd numeric default null,
  p_details jsonb default '{}'::jsonb
)
returns text
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_row public.spend_guard_provider_stops%rowtype;
begin
  insert into public.spend_guard_provider_stops as s (
    provider, active, trigger_kind, amount_usd, details, engaged_at, engage_count, updated_at
  )
  values (
    p_provider, true, p_trigger_kind, p_amount_usd, coalesce(p_details, '{}'::jsonb),
    now(), 1, now()
  )
  on conflict (provider) do update
    set active = true,
        trigger_kind = excluded.trigger_kind,
        amount_usd = excluded.amount_usd,
        details = excluded.details,
        outcome = '{}'::jsonb,
        engaged_at = now(),
        engage_count = s.engage_count + 1,
        cleared_at = null,
        cleared_by = null,
        rearm_at = null,
        updated_at = now()
    where not s.active
      and (s.rearm_at is null or s.rearm_at <= now())
  returning * into v_row;

  if found then
    return 'engaged';
  end if;

  select * into v_row from public.spend_guard_provider_stops where provider = p_provider;
  if v_row.active then
    return 'already_active';
  end if;
  return 'rearm_hold';
end;
$$;

-- Clear a stop. p_rearm_seconds: the kill switch will not engage again for
-- this provider before now() + p_rearm_seconds (the 24h detector windows still
-- contain the spend that tripped it). Returns false when no active stop exists.
create or replace function public.spend_guard_clear_provider_stop(
  p_provider text,
  p_cleared_by text,
  p_rearm_seconds integer default 86400
)
returns boolean
language plpgsql
security definer
set search_path = public, pg_temp
as $$
begin
  update public.spend_guard_provider_stops
     set active = false,
         cleared_at = now(),
         cleared_by = left(coalesce(p_cleared_by, 'unknown'), 256),
         rearm_at = now() + make_interval(secs => greatest(coalesce(p_rearm_seconds, 0), 0)),
         updated_at = now()
   where provider = p_provider
     and active;
  return found;
end;
$$;

revoke all on function public.spend_guard_engage_provider_stop(text, text, numeric, jsonb)
  from public, anon, authenticated;
grant execute on function public.spend_guard_engage_provider_stop(text, text, numeric, jsonb)
  to service_role;

revoke all on function public.spend_guard_clear_provider_stop(text, text, integer)
  from public, anon, authenticated;
grant execute on function public.spend_guard_clear_provider_stop(text, text, integer)
  to service_role;

alter table public.spend_guard_provider_stops enable row level security;
revoke all on public.spend_guard_provider_stops from public, anon, authenticated;
grant all on public.spend_guard_provider_stops to service_role;
