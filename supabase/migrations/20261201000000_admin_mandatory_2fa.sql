-- Admin panel mandatory 2FA + forced password rotation (gatewayz-admin PR #106).
-- Copied from gatewayz-admin so the backend migration pipeline applies it before the
-- admin code ships. Idempotent: adds columns/table only.

-- Mandatory 2FA + forced password rotation (2026-11 incident response).
--
-- Schema only: adds columns/tables, changes no existing value. Idempotent.
-- Must be applied BEFORE the app code from the same PR is deployed: the new
-- code reads these columns on every session re-check and Privy login.
-- The one-shot rotation itself is a separate script:
--   supabase/scripts/20261130_force_admin_password_rotation.sql

-- 1. admin_users (break-glass accounts)
alter table public.admin_users
  -- Set by the rotation script: the next login may only change the password.
  add column if not exists must_change_password boolean not null default false,
  -- Sessions signed in before this instant are ended (password change,
  -- 2FA reset, rotation script).
  add column if not exists sessions_valid_after timestamptz;

-- 2. Panel TOTP for Privy logins (the primary path). Privy users have no
-- admin_users row, so their second factor lives here, keyed by the backend
-- user id the Privy exchange returns. Same columns/encryption as admin_users.
create table if not exists public.admin_privy_second_factor (
  backend_user_id text primary key,
  email text not null,
  totp_secret text,
  totp_enabled boolean not null default false,
  totp_last_used_step bigint,
  backup_codes text[],
  sessions_valid_after timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- Server-only (service-role key) like the other admin tables.
alter table public.admin_privy_second_factor enable row level security;
revoke all on public.admin_privy_second_factor from anon, authenticated;
