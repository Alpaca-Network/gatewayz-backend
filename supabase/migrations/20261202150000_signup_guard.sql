-- Sign-up guard (src/services/signup_guard.py): decides at account creation
-- whether a new account receives the free sign-up grant, and records the
-- decision. Nothing here changes users, keys or balances.
--
-- 1. signup_blocked_domains (new): operator-managed email domains whose
--    sign-ups do not receive the free grant. A row covers its subdomains.
-- 2. signup_decisions (new): one row per new account with the decision, the
--    reason code, a keyed hash of the client address (never the address) and
--    the email domain (never the address).
-- 3. signup_guard_summary (new): decision counts for the admin page and alert.
-- 4. signup_guard_retro (new): read-only counts of existing accounts that the
--    domain rules would have gated.
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE). Service role only.
--
-- Down (manual): drop function signup_guard_retro, signup_guard_summary;
-- drop table signup_decisions, signup_blocked_domains.

-- 1. signup_blocked_domains ---------------------------------------------------------

create table if not exists public.signup_blocked_domains (
  domain text primary key
    check (domain = lower(domain) and domain ~ '^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$'),
  reason text check (reason is null or char_length(reason) <= 500),
  created_at timestamptz not null default now(),
  created_by text check (created_by is null or char_length(created_by) <= 200)
);

comment on table public.signup_blocked_domains is
  'Email domains (and their subdomains) whose sign-ups do not receive the free sign-up grant. Managed through /admin/signup-guard/blocked-domains.';

-- 2. signup_decisions ---------------------------------------------------------------

-- No foreign key to users: the history must outlive a deleted account, and
-- recording a decision must never wait on a lock on the users table.
create table if not exists public.signup_decisions (
  id bigint generated always as identity primary key,
  user_id bigint not null,
  decision text not null check (decision in ('eligible', 'gated')),
  reason text not null check (reason ~ '^[a-z_]{1,64}$'),
  details jsonb not null default '{}'::jsonb,
  ip_hash text check (ip_hash is null or char_length(ip_hash) <= 64),
  email_domain text check (email_domain is null or char_length(email_domain) <= 255),
  auth_method text check (auth_method is null or char_length(auth_method) <= 64),
  identity_source text check (identity_source is null or char_length(identity_source) <= 32),
  created_at timestamptz not null default now(),
  trial_granted_at timestamptz,
  trial_granted_by text check (trial_granted_by is null or char_length(trial_granted_by) <= 200)
);

comment on table public.signup_decisions is
  'Sign-up guard decision per new account. ip_hash is a keyed hash; no client address or email address is stored. trial_granted_at is set when an admin grants the trial to a gated account.';

create unique index if not exists signup_decisions_user_id_key
  on public.signup_decisions (user_id);

create index if not exists signup_decisions_created_at_idx
  on public.signup_decisions (created_at desc);

create index if not exists signup_decisions_ip_hash_idx
  on public.signup_decisions (ip_hash, created_at desc)
  where ip_hash is not null;

create index if not exists signup_decisions_email_domain_idx
  on public.signup_decisions (email_domain, created_at desc)
  where email_domain is not null;

-- 3. Summary ------------------------------------------------------------------------

-- Counts of decisions recorded at or after p_since: total, gated, gated by
-- reason, and the p_top email domains and address hashes by sign-ups.
create or replace function public.signup_guard_summary(
  p_since timestamptz,
  p_top integer default 10
)
returns jsonb
language sql
stable
security definer
set search_path = public, pg_temp
as $$
  with d as (
    select decision, reason, ip_hash, email_domain
    from public.signup_decisions
    where created_at >= p_since
  ),
  lim as (select greatest(1, least(coalesce(p_top, 10), 100)) as n)
  select jsonb_build_object(
    'since', p_since,
    'total', (select count(*) from d),
    'gated', (select count(*) from d where decision = 'gated'),
    'by_reason', coalesce((
      select jsonb_object_agg(r.reason, r.n)
      from (
        select reason, count(*) as n from d where decision = 'gated' group by reason
      ) r
    ), '{}'::jsonb),
    'top_domains', coalesce((
      select jsonb_agg(
        jsonb_build_object('domain', t.email_domain, 'signups', t.signups, 'gated', t.gated)
        order by t.signups desc, t.email_domain
      )
      from (
        select email_domain, count(*) as signups,
               count(*) filter (where decision = 'gated') as gated
        from d
        where email_domain is not null
        group by email_domain
        order by count(*) desc, email_domain
        limit (select n from lim)
      ) t
    ), '[]'::jsonb),
    'top_ip_hashes', coalesce((
      select jsonb_agg(
        jsonb_build_object('ip_hash', t.ip_hash, 'signups', t.signups, 'gated', t.gated)
        order by t.signups desc, t.ip_hash
      )
      from (
        select ip_hash, count(*) as signups,
               count(*) filter (where decision = 'gated') as gated
        from d
        where ip_hash is not null
        group by ip_hash
        order by count(*) desc, ip_hash
        limit (select n from lim)
      ) t
    ), '[]'::jsonb)
  );
$$;

comment on function public.signup_guard_summary(timestamptz, integer) is
  'Sign-up guard decision counts since p_since. Service role only.';

-- 4. Retro report -------------------------------------------------------------------

-- How many existing accounts each domain rule would have gated. Counts only;
-- reads users once and changes nothing.
--   placeholder_email: the stored email is on a p_placeholder domain.
--   blocked_domain: the email domain, or a parent of it, is in p_blocked.
--   domain_velocity: the account was created after p_domain_day_cap other
--     accounts on the same domain on the same UTC day; p_major and
--     p_placeholder domains are exempt. (The live rule uses a rolling 24
--     hours; the calendar day is an approximation.)
-- "funded" counts accounts that hold purchased credits or a subscription
-- allowance now.
create or replace function public.signup_guard_retro(
  p_blocked text[],
  p_major text[],
  p_placeholder text[],
  p_domain_day_cap integer default 20,
  p_top integer default 50
)
returns jsonb
language sql
stable
security definer
set search_path = public, pg_temp
as $$
  with u as (
    select
      u.id,
      nullif(lower(split_part(coalesce(u.email, ''), '@', 2)), '') as domain,
      (coalesce(u.purchased_credits, 0) > 0 or coalesce(u.subscription_allowance, 0) > 0)
        as funded,
      (u.created_at at time zone 'utc')::date as day,
      u.created_at
    from public.users u
  ),
  dom as (
    select
      x.domain,
      x.domain = any (coalesce(p_placeholder, '{}'::text[])) as is_placeholder,
      x.domain = any (coalesce(p_major, '{}'::text[])) as is_major,
      exists (
        select 1
        from unnest(coalesce(p_blocked, '{}'::text[])) b
        where x.domain = b or right(x.domain, char_length(b) + 1) = '.' || b
      ) as is_blocked
    from (select distinct domain from u where domain is not null) x
  ),
  flagged as (
    select
      u.id,
      u.domain,
      u.funded,
      (u.domain is null or coalesce(dom.is_placeholder, false)) as r_placeholder,
      coalesce(dom.is_blocked, false) as r_blocked,
      (
        u.domain is not null
        and not coalesce(dom.is_placeholder, false)
        and not coalesce(dom.is_major, false)
        and row_number() over (partition by u.domain, u.day order by u.created_at, u.id)
            > greatest(coalesce(p_domain_day_cap, 20), 0)
      ) as r_velocity
    from u
    left join dom on dom.domain = u.domain
  ),
  lim as (select greatest(1, least(coalesce(p_top, 50), 500)) as n)
  select jsonb_build_object(
    'total_accounts', (select count(*) from flagged),
    'rules', jsonb_build_object(
      'placeholder_email', jsonb_build_object(
        'accounts', (select count(*) from flagged where r_placeholder),
        'funded', (select count(*) from flagged where r_placeholder and funded)),
      'blocked_domain', jsonb_build_object(
        'accounts', (select count(*) from flagged where r_blocked),
        'funded', (select count(*) from flagged where r_blocked and funded)),
      'domain_velocity', jsonb_build_object(
        'accounts', (select count(*) from flagged where r_velocity),
        'funded', (select count(*) from flagged where r_velocity and funded)),
      'any_rule', jsonb_build_object(
        'accounts',
          (select count(*) from flagged where r_placeholder or r_blocked or r_velocity),
        'funded',
          (select count(*) from flagged
           where (r_placeholder or r_blocked or r_velocity) and funded))
    ),
    'top_domains', coalesce((
      select jsonb_agg(
        jsonb_build_object(
          'domain', t.domain, 'accounts', t.accounts, 'funded', t.funded,
          'placeholder_email', t.placeholder_email, 'blocked_domain', t.blocked_domain,
          'domain_velocity', t.domain_velocity)
        order by t.accounts desc, t.domain
      )
      from (
        select
          domain,
          count(*) as accounts,
          count(*) filter (where funded) as funded,
          count(*) filter (where r_placeholder) as placeholder_email,
          count(*) filter (where r_blocked) as blocked_domain,
          count(*) filter (where r_velocity) as domain_velocity
        from flagged
        where domain is not null and (r_placeholder or r_blocked or r_velocity)
        group by domain
        order by count(*) desc, domain
        limit (select n from lim)
      ) t
    ), '[]'::jsonb)
  );
$$;

comment on function public.signup_guard_retro(text[], text[], text[], integer, integer) is
  'Read-only counts of existing accounts the sign-up guard domain rules would have gated. Service role only.';

-- 5. Grants and RLS -------------------------------------------------------------------

revoke all on function public.signup_guard_summary(timestamptz, integer)
  from public, anon, authenticated;
grant execute on function public.signup_guard_summary(timestamptz, integer) to service_role;

revoke all on function public.signup_guard_retro(text[], text[], text[], integer, integer)
  from public, anon, authenticated;
grant execute on function public.signup_guard_retro(text[], text[], text[], integer, integer)
  to service_role;

alter table public.signup_blocked_domains enable row level security;
revoke all on public.signup_blocked_domains from public, anon, authenticated;
grant all on public.signup_blocked_domains to service_role;

alter table public.signup_decisions enable row level security;
revoke all on public.signup_decisions from public, anon, authenticated;
grant all on public.signup_decisions to service_role;
