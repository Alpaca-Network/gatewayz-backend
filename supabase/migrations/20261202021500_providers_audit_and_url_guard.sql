-- providers: change audit and URL guard.
--
-- The providers table configures where the gateway sends each provider's API
-- key (base_url and the endpoint URLs in metadata) and which env var holds
-- it. The precise per-provider allowlist of hosts and env var names lives in
-- code (src/security/upstream_guard.py) and is the control. This migration
-- adds defence in depth at the database:
--
-- 1. providers_audit (new): an append-only record of every insert, delete and
--    meaningful update of a providers row: who (database role, JWT role and
--    subject, client user agent and forwarded-for), when, and the row before
--    and after. Health telemetry updates (health_status,
--    average_response_time_ms, last_health_check_at, updated_at only) are not
--    recorded. service_role may read it; nobody may update, delete or
--    truncate it.
-- 2. providers_guard_urls (BEFORE INSERT/UPDATE trigger on providers): rejects
--    a write whose base_url, or any URL-looking string in metadata, is not
--    https, carries userinfo, or points at an IP literal, a local name, or a
--    request-capture / tunnelling service. On UPDATE only what the write
--    changes is checked (base_url when it changes, metadata strings the row
--    did not already hold), so existing rows are never re-validated by an
--    unrelated write (health updates, activation, another metadata key).
--
-- Additive and idempotent (IF NOT EXISTS, CREATE OR REPLACE, DROP TRIGGER IF
-- EXISTS). No existing row is read, changed or validated by this migration,
-- and no CHECK constraint is added.
--
-- Down (manual): drop trigger providers_audit_capture_trg,
-- providers_guard_urls_trg on public.providers; drop function
-- providers_audit_capture, providers_guard_urls, providers_url_problem,
-- providers_audit_immutable; drop table providers_audit.

-- 1. Audit table -----------------------------------------------------------------

create table if not exists public.providers_audit (
  id bigint generated always as identity primary key,
  provider_id integer,
  slug text,
  operation text not null check (operation in ('INSERT', 'UPDATE', 'DELETE')),
  changed_at timestamptz not null default now(),
  -- Effective role of the writer (SET ROLE value, e.g. service_role), and the
  -- role the session logged in as.
  db_role text,
  session_role text,
  -- From PostgREST, when the write came through the API.
  jwt_role text,
  jwt_sub text,
  client_user_agent text,
  client_forwarded_for text,
  old_row jsonb,
  new_row jsonb
);

comment on table public.providers_audit is
  'Append-only audit of changes to public.providers (who, when, row before and after).';

create index if not exists idx_providers_audit_changed_at
  on public.providers_audit (changed_at desc);
create index if not exists idx_providers_audit_provider
  on public.providers_audit (provider_id, changed_at desc);

alter table public.providers_audit enable row level security;
revoke all on public.providers_audit from public, anon, authenticated, service_role;
grant select on public.providers_audit to service_role;
revoke all on sequence public.providers_audit_id_seq
  from public, anon, authenticated, service_role;

-- 2. Audit rows cannot be changed or removed ---------------------------------------

create or replace function public.providers_audit_immutable()
returns trigger
language plpgsql
set search_path = pg_catalog, pg_temp
as $$
begin
  raise exception 'providers_audit is append-only'
    using errcode = 'insufficient_privilege';
end;
$$;

drop trigger if exists providers_audit_no_change on public.providers_audit;
create trigger providers_audit_no_change
  before update or delete on public.providers_audit
  for each row execute function public.providers_audit_immutable();

drop trigger if exists providers_audit_no_truncate on public.providers_audit;
create trigger providers_audit_no_truncate
  before truncate on public.providers_audit
  for each statement execute function public.providers_audit_immutable();

-- 3. Capture changes to providers --------------------------------------------------

create or replace function public.providers_audit_capture()
returns trigger
language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp
as $$
declare
  v_old jsonb;
  v_new jsonb;
  v_claims jsonb;
  v_headers jsonb;
  v_role text;
  v_telemetry constant text[] := array[
    'health_status', 'average_response_time_ms', 'last_health_check_at', 'updated_at'
  ];
begin
  if tg_op <> 'INSERT' then
    v_old := to_jsonb(old);
  end if;
  if tg_op <> 'DELETE' then
    v_new := to_jsonb(new);
  end if;

  -- Health telemetry only: not a configuration change.
  if tg_op = 'UPDATE' and (v_old - v_telemetry) = (v_new - v_telemetry) then
    return null;
  end if;

  begin
    v_claims := nullif(current_setting('request.jwt.claims', true), '')::jsonb;
  exception when others then
    v_claims := null;
  end;
  begin
    v_headers := nullif(current_setting('request.headers', true), '')::jsonb;
  exception when others then
    v_headers := null;
  end;
  -- Inside a SECURITY DEFINER function current_user is the function owner;
  -- the "role" setting still holds the writer's SET ROLE value.
  v_role := nullif(nullif(current_setting('role', true), ''), 'none');

  insert into public.providers_audit (
    provider_id, slug, operation, db_role, session_role,
    jwt_role, jwt_sub, client_user_agent, client_forwarded_for, old_row, new_row
  )
  values (
    coalesce((v_new ->> 'id')::integer, (v_old ->> 'id')::integer),
    coalesce(v_new ->> 'slug', v_old ->> 'slug'),
    tg_op,
    coalesce(v_role, session_user::text),
    session_user::text,
    left(v_claims ->> 'role', 128),
    left(v_claims ->> 'sub', 256),
    left(v_headers ->> 'user-agent', 512),
    left(v_headers ->> 'x-forwarded-for', 512),
    v_old,
    v_new
  );
  return null;
end;
$$;

revoke all on function public.providers_audit_capture() from public, anon, authenticated;

drop trigger if exists providers_audit_capture_trg on public.providers;
create trigger providers_audit_capture_trg
  after insert or update or delete on public.providers
  for each row execute function public.providers_audit_capture();

-- 4. URL guard on providers ---------------------------------------------------------

-- Why p_value must not be stored, or NULL when it is acceptable. Only strings
-- that look like a URL (scheme://...) are judged; anything else passes.
create or replace function public.providers_url_problem(p_value text)
returns text
language plpgsql
immutable
set search_path = pg_catalog, pg_temp
as $$
declare
  v_value text := lower(btrim(coalesce(p_value, '')));
  v_authority text;
  v_host text;
begin
  if v_value !~ '^[a-z][a-z0-9+.-]*://' then
    return null;
  end if;
  if v_value !~ '^https://' then
    return 'scheme is not https';
  end if;
  v_authority := substring(v_value from '^https://([^/?#]*)');
  if v_authority is null or v_authority = '' then
    return 'no host';
  end if;
  if position('@' in v_authority) > 0 or position(E'\\' in v_authority) > 0 then
    return 'userinfo in URL';
  end if;
  if left(v_authority, 1) = '[' then
    return 'IP literal host';
  end if;
  v_host := regexp_replace(v_authority, ':[0-9]*$', '');
  v_host := regexp_replace(v_host, '\.$', '');
  if v_host ~ '^[0-9.]+$' or v_host ~ '(^|\.)(0x[0-9a-f]*|[0-9]+)$' then
    return 'IP literal host';
  end if;
  if v_host !~ '\.' or v_host ~ '(^|\.)(localhost|local|internal|lan|home|test|invalid|example)$' then
    return 'local host name';
  end if;
  if v_host ~ ('(^|\.)('
      || 'webhook\.site|requestbin\.com|requestbin\.net|requestcatcher\.com|pipedream\.net|'
      || 'beeceptor\.com|mockbin\.org|hookbin\.com|httpbin\.org|postb\.in|ptsv2\.com|'
      || 'ngrok\.io|ngrok\.app|ngrok\.dev|ngrok-free\.app|ngrok-free\.dev|trycloudflare\.com|'
      || 'loca\.lt|localtunnel\.me|serveo\.net|localhost\.run|lhr\.life|tunnelmole\.net|'
      || 'interact\.sh|oast\.fun|oast\.pro|oast\.live|oast\.site|oast\.online|oast\.me|'
      || 'oastify\.com|burpcollaborator\.net|dnslog\.cn|pastebin\.com'
      || ')$') then
    return 'request capture or tunnelling host';
  end if;
  return null;
end;
$$;

create or replace function public.providers_guard_urls()
returns trigger
language plpgsql
set search_path = pg_catalog, public, pg_temp
as $$
declare
  v_problem text;
  v_item jsonb;
  v_check_base_url boolean := true;
  v_check_metadata boolean := true;
  v_old_strings jsonb := '[]'::jsonb;
begin
  -- On UPDATE only what the write changes is checked: base_url when it
  -- changes, and metadata strings the row did not already hold. (OLD is not
  -- available on INSERT, so it is only read in this branch.)
  if tg_op = 'UPDATE' then
    v_check_base_url := new.base_url is distinct from old.base_url;
    v_check_metadata := new.metadata is distinct from old.metadata;
    if v_check_metadata and old.metadata is not null then
      select coalesce(jsonb_agg(value), '[]'::jsonb) into v_old_strings
      from jsonb_path_query(old.metadata, 'strict $.**') as t(value)
      where jsonb_typeof(value) = 'string';
    end if;
  end if;

  if v_check_base_url then
    v_problem := public.providers_url_problem(new.base_url);
    if v_problem is not null then
      raise exception 'providers.base_url rejected: %', v_problem
        using errcode = 'check_violation';
    end if;
  end if;

  if v_check_metadata and new.metadata is not null then
    for v_item in
      select value from jsonb_path_query(new.metadata, 'strict $.**') as t(value)
      where jsonb_typeof(value) = 'string'
    loop
      continue when v_old_strings @> jsonb_build_array(v_item);
      v_problem := public.providers_url_problem(v_item #>> '{}');
      if v_problem is not null then
        raise exception 'providers.metadata URL rejected: %', v_problem
          using errcode = 'check_violation';
      end if;
    end loop;
  end if;
  return new;
end;
$$;

revoke all on function public.providers_guard_urls() from public, anon, authenticated;

drop trigger if exists providers_guard_urls_trg on public.providers;
create trigger providers_guard_urls_trg
  before insert or update on public.providers
  for each row execute function public.providers_guard_urls();
