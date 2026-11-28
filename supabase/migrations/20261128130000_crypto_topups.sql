-- Stablecoin top-up: an account funds its own credits by sending USDC/USDT
-- on-chain to the Gatewayz treasury and claiming the transaction
-- (src/services/billing/crypto_topup.py, docs/api/crypto-topup.md).
--
-- 1. crypto_topups (new): one row per credited token transfer (one ERC-20
--    Transfer log). UNIQUE (chain, tx_hash, log_index) is the double-spend
--    guard: a transfer can be recorded, and so credited, exactly once, for
--    exactly one account. The row is written BEFORE the credit is added; the
--    credit itself goes through the existing atomic_add_credits, idempotent on
--    credit_request_id.
-- 2. crypto_topup_record_claim (new): records the transfers of one claim
--    under the users row lock, after checking the account's daily cap and
--    that the transaction is not already another account's. All or nothing.
--
-- Rows are never deleted by the application: a user deleted later keeps the
-- row (user_id set null), so the transfer still cannot be claimed again.
--
-- The application calls none of this while CRYPTO_TOPUP_ENABLED is off.
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE).
--
-- Down (manual): drop function crypto_topup_record_claim; drop table
-- crypto_topups.

-- 1. crypto_topups -------------------------------------------------------------

create table if not exists public.crypto_topups (
  id bigint generated always as identity primary key,
  user_id bigint references public.users(id) on delete set null,
  -- Gatewayz chain key (base, ethereum, base-sepolia, ...) and its numeric id.
  chain text not null check (chain ~ '^[a-z0-9-]{1,32}$'),
  chain_id bigint,
  -- Lower-case hex. 0x-prefixed for EVM; the optional prefix leaves room for
  -- non-EVM chains (e.g. a Cardano tx id) without a schema change.
  tx_hash text not null check (tx_hash ~ '^(0x)?[0-9a-f]{64}$'),
  -- EVM: the Transfer log's logIndex. Non-EVM: the output index.
  log_index integer not null check (log_index >= 0),
  token_symbol text not null,
  token_address text not null,
  from_address text not null,
  to_address text not null,
  amount_raw numeric(78, 0) not null check (amount_raw > 0),
  decimals smallint not null check (decimals between 0 and 36),
  amount_usd numeric(20, 6) not null check (amount_usd > 0),
  block_number bigint not null,
  block_hash text not null,
  confirmations integer not null,
  credit_request_id uuid not null,
  status text not null default 'pending_credit'
    check (status in ('pending_credit', 'credited', 'credit_failed')),
  created_at timestamptz not null default now(),
  credited_at timestamptz,
  constraint uq_crypto_topups_transfer unique (chain, tx_hash, log_index)
);

create index if not exists idx_crypto_topups_user_created
  on public.crypto_topups (user_id, created_at desc);
create index if not exists idx_crypto_topups_chain_tx
  on public.crypto_topups (chain, tx_hash);

comment on table public.crypto_topups is
  'Stablecoin transfers to the treasury credited to an account. UNIQUE (chain, tx_hash, log_index) stops any transfer being credited twice or to two accounts.';
comment on column public.crypto_topups.credit_request_id is
  'credit_transactions.request_id of the grant (atomic_add_credits idempotency key).';

-- 2. crypto_topup_record_claim ---------------------------------------------------

-- Record the transfers of one claim. p_transfers is a JSON array of
-- {log_index, token_symbol, token_address, from_address, to_address,
--  amount_raw, decimals, amount_usd}; the other arguments are shared by every
-- row. Takes the users row lock (the lock atomic_add_credits also takes), so
-- one account's concurrent claims are serialised and the daily cap holds.
-- Returns {status: inserted, ids, used_today_usd} or
-- {status: refused, reason}:
--   invalid, no_account, claimed_by_other (a transfer of this transaction is
--   already another account's), exists (one of these transfers is already
--   recorded), daily_cap (with used_today_usd).
create or replace function public.crypto_topup_record_claim(
  p_user_id bigint,
  p_chain text,
  p_chain_id bigint,
  p_tx_hash text,
  p_block_number bigint,
  p_block_hash text,
  p_confirmations integer,
  p_credit_request_id uuid,
  p_transfers jsonb,
  p_daily_cap_usd numeric
) returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_total numeric;
  v_used numeric;
  v_day_start timestamptz := date_trunc('day', now() at time zone 'utc') at time zone 'utc';
  v_ids bigint[];
begin
  if p_user_id is null or p_chain is null or p_tx_hash is null or p_credit_request_id is null
     or p_transfers is null or jsonb_typeof(p_transfers) <> 'array'
     or jsonb_array_length(p_transfers) = 0 then
    return jsonb_build_object('status', 'refused', 'reason', 'invalid');
  end if;

  perform 1 from public.users where id = p_user_id for update;
  if not found then
    return jsonb_build_object('status', 'refused', 'reason', 'no_account');
  end if;

  if exists (
    select 1 from public.crypto_topups
    where chain = p_chain and tx_hash = p_tx_hash
      and user_id is distinct from p_user_id
  ) then
    return jsonb_build_object('status', 'refused', 'reason', 'claimed_by_other');
  end if;

  if exists (
    select 1 from public.crypto_topups c
    join jsonb_array_elements(p_transfers) t
      on c.log_index = (t ->> 'log_index')::integer
    where c.chain = p_chain and c.tx_hash = p_tx_hash
  ) then
    return jsonb_build_object('status', 'refused', 'reason', 'exists');
  end if;

  select coalesce(sum((t ->> 'amount_usd')::numeric), 0) into v_total
  from jsonb_array_elements(p_transfers) t;

  select coalesce(sum(amount_usd), 0) into v_used
  from public.crypto_topups
  where user_id = p_user_id and created_at >= v_day_start;

  if p_daily_cap_usd is not null and v_used + v_total > p_daily_cap_usd then
    return jsonb_build_object(
      'status', 'refused', 'reason', 'daily_cap', 'used_today_usd', v_used
    );
  end if;

  begin
    with ins as (
      insert into public.crypto_topups (
        user_id, chain, chain_id, tx_hash, log_index, token_symbol, token_address,
        from_address, to_address, amount_raw, decimals, amount_usd,
        block_number, block_hash, confirmations, credit_request_id
      )
      select
        p_user_id, p_chain, p_chain_id, p_tx_hash, (t ->> 'log_index')::integer,
        t ->> 'token_symbol', t ->> 'token_address', t ->> 'from_address',
        t ->> 'to_address', (t ->> 'amount_raw')::numeric, (t ->> 'decimals')::smallint,
        (t ->> 'amount_usd')::numeric, p_block_number, p_block_hash, p_confirmations,
        p_credit_request_id
      from jsonb_array_elements(p_transfers) t
      returning id
    )
    select array_agg(id) into v_ids from ins;
  exception when unique_violation then
    -- Another account recorded one of these transfers between the checks
    -- above and the insert (its claim does not hold this users row lock).
    return jsonb_build_object('status', 'refused', 'reason', 'exists');
  end;

  return jsonb_build_object(
    'status', 'inserted', 'ids', to_jsonb(v_ids), 'used_today_usd', v_used + v_total
  );
end;
$$;

-- 3. Grants and row-level security: service_role only. --------------------------

revoke all on function public.crypto_topup_record_claim(
  bigint, text, bigint, text, bigint, text, integer, uuid, jsonb, numeric
) from public, anon, authenticated;
grant execute on function public.crypto_topup_record_claim(
  bigint, text, bigint, text, bigint, text, integer, uuid, jsonb, numeric
) to service_role;

alter table public.crypto_topups enable row level security;
revoke all on public.crypto_topups from public, anon, authenticated;
grant all on public.crypto_topups to service_role;
