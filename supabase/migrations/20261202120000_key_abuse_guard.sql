-- Key abuse guard (src/services/abuse_guard/): detects an API key sending an
-- unusual volume of requests and places a temporary block on it. Nothing here
-- changes keys, balances or requests: blocks are separate rows that expire on
-- their own, and api_keys_new.is_active is never touched.
--
-- 1. api_key_blocks (new): one row per block event (append-only). A key is
--    blocked while it has a row with lifted_at IS NULL and expires_at > now().
-- 2. abuse_guard_key_activity (new): per-key request, failure and token
--    totals over the trailing 15 and 60 minutes, for keys at or above one of
--    the given thresholds.
-- 3. abuse_guard_place_block (new): places a block for a key, atomically per
--    key, with escalation when the key was blocked recently.
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE). Service role only.
--
-- No index is added on chat_completion_requests. The activity function reads
-- one hour of rows by created_at, which idx_ccr_created_at_desc
-- (20260915183000) already serves as a range scan; the per-key grouping is done
-- on that hour of rows in memory. A new (api_key_id, created_at) index would
-- not make the range scan cheaper and would add a write to every request, and
-- building it in this migration's transaction would hold a SHARE lock (writes
-- blocked) on a multi-million-row table for the length of the build.
--
-- Down (manual): drop function abuse_guard_place_block, abuse_guard_key_activity;
-- drop table api_key_blocks.

-- 1. api_key_blocks ---------------------------------------------------------------

-- No foreign key to api_keys_new: the history must outlive a deleted key, and
-- placing a block must never wait on a lock on the keys table.
create table if not exists public.api_key_blocks (
  id bigint generated always as identity primary key,
  api_key_id bigint not null,
  user_id bigint,
  rule text not null check (rule ~ '^[a-z_]{1,64}$'),
  reason jsonb not null default '{}'::jsonb,
  blocked_at timestamptz not null default now(),
  expires_at timestamptz not null,
  lifted_at timestamptz,
  lifted_by text check (lifted_by is null or char_length(lifted_by) <= 200),
  constraint api_key_blocks_expiry_after_start check (expires_at > blocked_at)
);

comment on table public.api_key_blocks is
  'Temporary API key blocks placed by the key abuse guard or an admin. Append-only; a block ends at expires_at or when lifted_at is set.';

create index if not exists api_key_blocks_key_blocked_at_idx
  on public.api_key_blocks (api_key_id, blocked_at desc);

create index if not exists api_key_blocks_active_idx
  on public.api_key_blocks (expires_at)
  where lifted_at is null;

-- 2. Per-key activity -------------------------------------------------------------

-- One row per API key whose trailing activity reaches at least one threshold:
--   failed_60m   >= p_min_failed_60m, or
--   tokens_15m   >= p_min_tokens_15m, or
--   requests_15m >= p_min_requests_15m.
-- Rows without an api_key_id (anonymous traffic) are ignored. "failed" is
-- status = 'failed' (includes requests refused before routing, such as plan
-- limit rejections). Token totals count requests that were served (status
-- other than 'failed'): a refused request records its prompt size but used
-- no tokens.
--
-- Requests at or before the key's most recent block (or the lifting of it) are
-- not counted, so the traffic that caused a block cannot trip the rules a
-- second time, and a key whose block an admin lifted starts from zero.
--
-- observed_at is the database clock at the time of the read; the caller hands
-- it back to abuse_guard_place_block.
create or replace function public.abuse_guard_key_activity(
  p_min_failed_60m bigint default 600,
  p_min_tokens_15m bigint default 5000000,
  p_min_requests_15m bigint default 3000,
  p_now timestamptz default now()
)
returns table (
  api_key_id bigint,
  user_id bigint,
  requests_15m bigint,
  failed_15m bigint,
  tokens_15m bigint,
  requests_60m bigint,
  failed_60m bigint,
  tokens_60m bigint,
  distinct_models_60m bigint,
  first_request_at timestamptz,
  last_request_at timestamptz,
  top_models jsonb,
  observed_at timestamptz
)
language sql
stable
security definer
set search_path = public, pg_temp
as $$
  with floors as (
    select b.api_key_id as key_id,
           max(greatest(b.blocked_at, coalesce(b.lifted_at, b.blocked_at))) as floor_ts
    from public.api_key_blocks b
    where b.blocked_at >= p_now - interval '60 minutes'
       or b.lifted_at >= p_now - interval '60 minutes'
    group by b.api_key_id
  ),
  recent as (
    select r.api_key_id::bigint as key_id,
           r.user_id::bigint as uid,
           r.model_id as mid,
           coalesce(r.status = 'failed', false) as is_failed,
           r.created_at as ts,
           (coalesce(r.input_tokens, 0) + coalesce(r.output_tokens, 0))::bigint as tokens
    from public.chat_completion_requests r
    left join floors f on f.key_id = r.api_key_id
    where r.created_at >= p_now - interval '60 minutes'
      and r.created_at <= p_now
      and r.api_key_id is not null
      and (f.floor_ts is null or r.created_at > f.floor_ts)
  ),
  per_key as (
    select rc.key_id,
           max(rc.uid) as uid,
           count(*) filter (where rc.ts >= p_now - interval '15 minutes') as req_15m,
           count(*) filter (where rc.is_failed and rc.ts >= p_now - interval '15 minutes')
             as fail_15m,
           coalesce(sum(rc.tokens) filter (
             where not rc.is_failed and rc.ts >= p_now - interval '15 minutes'), 0) as tok_15m,
           count(*) as req_60m,
           count(*) filter (where rc.is_failed) as fail_60m,
           coalesce(sum(rc.tokens) filter (where not rc.is_failed), 0) as tok_60m,
           count(distinct rc.mid) as models_60m,
           min(rc.ts) as first_ts,
           max(rc.ts) as last_ts
    from recent rc
    group by rc.key_id
    having count(*) filter (where rc.is_failed) >= p_min_failed_60m
        or coalesce(sum(rc.tokens) filter (
             where not rc.is_failed and rc.ts >= p_now - interval '15 minutes'), 0)
           >= p_min_tokens_15m
        or count(*) filter (where rc.ts >= p_now - interval '15 minutes') >= p_min_requests_15m
  ),
  per_model as (
    select rc.key_id,
           rc.mid,
           count(*) as n,
           row_number() over (partition by rc.key_id order by count(*) desc, rc.mid) as rn
    from recent rc
    join per_key pk on pk.key_id = rc.key_id
    where rc.mid is not null
    group by rc.key_id, rc.mid
  ),
  top as (
    select pm.key_id,
           jsonb_agg(
             jsonb_build_object('model', coalesce(m.model_name, pm.mid::text), 'requests', pm.n)
             order by pm.n desc, pm.mid
           ) as models
    from per_model pm
    left join public.models m on m.id = pm.mid
    where pm.rn <= 3
    group by pm.key_id
  )
  select pk.key_id,
         pk.uid,
         pk.req_15m::bigint,
         pk.fail_15m::bigint,
         pk.tok_15m::bigint,
         pk.req_60m::bigint,
         pk.fail_60m::bigint,
         pk.tok_60m::bigint,
         pk.models_60m::bigint,
         pk.first_ts,
         pk.last_ts,
         coalesce(t.models, '[]'::jsonb),
         p_now
  from per_key pk
  left join top t on t.key_id = pk.key_id
  order by pk.req_60m desc, pk.key_id
  limit 200;
$$;

-- 3. Place a block ------------------------------------------------------------------

-- Inserts one block row for the key and returns
--   {placed, block_id, blocked_at, expires_at, escalated, active}.
--
-- p_observed_at (from abuse_guard_key_activity) marks an automatic block. When
-- the key's newest block was placed at or after that time, another API replica
-- already acted on the same evidence: nothing is inserted and that block is
-- returned with placed = false. Otherwise, a key that is still blocked, or
-- whose newest block was placed within p_escalation_window_minutes, gets
-- p_escalated_minutes instead of p_minutes (escalated = true).
--
-- p_observed_at NULL is a manual block: always inserted, never escalated.
-- The advisory lock serialises callers per key for the transaction.
create or replace function public.abuse_guard_place_block(
  p_api_key_id bigint,
  p_user_id bigint,
  p_rule text,
  p_reason jsonb,
  p_minutes integer,
  p_escalated_minutes integer default 1440,
  p_escalation_window_minutes integer default 1440,
  p_observed_at timestamptz default null
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_now timestamptz := clock_timestamp();
  v_last public.api_key_blocks%rowtype;
  v_found boolean;
  v_escalated boolean := false;
  v_minutes integer := greatest(coalesce(p_minutes, 60), 1);
  v_row public.api_key_blocks%rowtype;
begin
  if p_api_key_id is null then
    raise exception 'abuse_guard_place_block: api key id is required';
  end if;

  perform pg_advisory_xact_lock(
    hashtextextended('abuse_guard_block:' || p_api_key_id::text, 0)
  );

  select b.* into v_last
  from public.api_key_blocks b
  where b.api_key_id = p_api_key_id
  order by b.blocked_at desc, b.id desc
  limit 1;
  v_found := found;

  if p_observed_at is not null and v_found then
    if v_last.blocked_at >= p_observed_at then
      return jsonb_build_object(
        'placed', false,
        'block_id', v_last.id,
        'blocked_at', v_last.blocked_at,
        'expires_at', v_last.expires_at,
        'escalated', coalesce((v_last.reason ->> 'escalated')::boolean, false),
        'active', v_last.lifted_at is null and v_last.expires_at > v_now
      );
    end if;
    v_escalated :=
      (v_last.lifted_at is null and v_last.expires_at > v_now)
      or v_last.blocked_at
         > v_now - make_interval(mins => greatest(coalesce(p_escalation_window_minutes, 0), 0));
  end if;

  if v_escalated then
    v_minutes := greatest(v_minutes, coalesce(p_escalated_minutes, v_minutes));
  end if;

  insert into public.api_key_blocks
    (api_key_id, user_id, rule, reason, blocked_at, expires_at)
  values (
    p_api_key_id,
    p_user_id,
    p_rule,
    coalesce(p_reason, '{}'::jsonb)
      || jsonb_build_object('escalated', v_escalated, 'minutes', v_minutes)
      || case when v_escalated
              then jsonb_build_object('previous_block_id', v_last.id)
              else '{}'::jsonb end,
    v_now,
    v_now + make_interval(mins => v_minutes)
  )
  returning * into v_row;

  return jsonb_build_object(
    'placed', true,
    'block_id', v_row.id,
    'blocked_at', v_row.blocked_at,
    'expires_at', v_row.expires_at,
    'escalated', v_escalated,
    'active', true
  );
end;
$$;

-- 4. Grants and row-level security: service_role only. ----------------------------

revoke all on function public.abuse_guard_key_activity(bigint, bigint, bigint, timestamptz)
  from public, anon, authenticated;
grant execute on function public.abuse_guard_key_activity(bigint, bigint, bigint, timestamptz)
  to service_role;

revoke all on function public.abuse_guard_place_block(
  bigint, bigint, text, jsonb, integer, integer, integer, timestamptz
) from public, anon, authenticated;
grant execute on function public.abuse_guard_place_block(
  bigint, bigint, text, jsonb, integer, integer, integer, timestamptz
) to service_role;

alter table public.api_key_blocks enable row level security;
revoke all on public.api_key_blocks from public, anon, authenticated;
grant all on public.api_key_blocks to service_role;
