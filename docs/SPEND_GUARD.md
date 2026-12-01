# Spend guard

Background job that alerts when model usage is not backed by money paid
through Gatewayz, and can disable a provider key whose spend is not
Gatewayz's (kill switch). Code: `src/services/spend_guard/`, migration
`supabase/migrations/20261201120000_spend_guard.sql`, admin view
`GET /admin/spend-guard`.

## What it checks

Every `SPEND_GUARD_INTERVAL_MINUTES` (default 15), from the API process
(APScheduler, started in `src/services/startup.py`, defined in
`src/services/scheduled_sync.py`):

1. **Provider reconciliation.** For each provider with a cost API, the spend
   the provider reports is compared with what Gatewayz recorded for requests it
   served on that provider over the same window
   (`chat_completion_requests.cost_usd` joined to `models` and `providers.slug`,
   divided by `PRICING_MARKUP` to get provider cost). An alert fires when the
   provider number exceeds the Gatewayz number by more than
   `SPEND_GUARD_GAP_USD` (default $5): spend on the provider account that never
   went through Gatewayz billing, such as a leaked or shared provider key.

   | Provider | API | Windows |
   |---|---|---|
   | Anthropic | `GET /v1/organizations/analytics/cost` (Admin API key) | last 1h and 24h, ending at the provider's `data_refreshed_at` (data lags about 4h, up to 24h) |
   | OpenAI | `GET /v1/organization/costs` (Admin key) | since the previous UTC midnight (daily buckets only) |
   | All others | none integrated | reported as **unverifiable**, never ok |

   A provider whose key is missing is unverifiable; one whose API call fails is
   an error (and alerts). Neither is ever shown as ok.

2. **Unbacked usage, per account, last 24h.**
   - usage = ledger charges (`credit_transactions` `api_usage`) + served
     requests with a cost and no matching charge + the unbilled part of charges
     that drained the balance (`metadata.balance_drained` / `unbilled_usd`);
   - paid = lifetime settled `payments` rows (Stripe and crypto), excluding
     rows whose metadata description starts with `Test` (written by automated
     tests). Subscription allowance grants are **not** counted: the renewal
     ledger row records the tier and amount but no Stripe invoice id, so it
     cannot be tied to money received (migration
     `20261201130000_spend_guard_paid_money.sql`). The ledger also contains
     rows written by automated tests (descriptions starting `Test `), which are
     never paid money;
   - cover = paid minus lifetime usage before the window (at least 0);
   - unbacked = usage minus cover (at least 0).

   Trial, bonus, coupon, admin-granted and subscription-allowance credit and
   anything served without a charge count as unbacked. Alert when unbacked exceeds
   `SPEND_GUARD_UNBACKED_USD` (default $5). A second alert fires when served
   usage without a charge plus unbilled shortfalls exceed
   `SPEND_GUARD_UNBILLED_MIN_USD` (default $0.01).

## Alerts

Each alert is logged at ERROR as one `SPEND_GUARD_ALERT {json}` line, captured
to Sentry, and emailed to `SPEND_GUARD_ALERT_EMAIL` (Resend). One alert per
(kind, provider or account) per `SPEND_GUARD_DEDUPE_HOURS` (default 6),
deduplicated in the database across replicas.

With `SPEND_GUARD_AUTO_SUSPEND=true` (default false) an account over the
unbacked threshold has all its API keys deactivated (`revoke_user_keys`, which
also clears the legacy key) when its alert goes out; the alert lists the keys.

## Kill switch

With `SPEND_GUARD_KILL_SWITCH=true` (default false) the spend guard disables
Gatewayz's own provider key when the provider's spend is measurably not
Gatewayz's. Code: `src/services/spend_guard/kill_switch.py`,
`provider_keys.py`, `emergency_stop.py`; migration
`20261201140000_spend_guard_provider_stops.sql`.

**Triggers**, only on numbers the provider actually reported (never on an
error or unverifiable result):

- the reconciliation gap in any window exceeds `SPEND_GUARD_KILL_GAP_USD`
  (default $10);
- the provider-reported spend over the last day exceeds
  `SPEND_GUARD_DAILY_CEILING_<PROVIDER>_USD` (optional; Anthropic: the 24h
  window, OpenAI: the current UTC day bucket). A ceiling breach also alerts
  when the switch is off.

**When it fires** (once: `spend_guard_engage_provider_stop` lets exactly one
replica act; an active stop is never engaged twice):

1. Emergency stop: Gatewayz stops using its own key for that provider at
   once on the replica that fired, and on the others within 30 seconds.
   Requests that would use it fail with HTTP 503, error type
   `provider_disabled`; chat requests fail over to other providers first.
   Requests with a customer's own key (BYOK) are not blocked.
2. Provider key disabled through the provider's Admin API:
   - Anthropic: `POST /v1/organizations/api_keys/{id}` with
     `{"status": "inactive"}` (reversible). The key is the one whose
     `partial_key_hint` matches `ANTHROPIC_API_KEY`, or
     `SPEND_GUARD_ANTHROPIC_KEY_ID`.
   - OpenAI: `DELETE /v1/organization/projects/{project}/api_keys/{id}`
     (irreversible: project keys cannot be disabled). Needs
     `SPEND_GUARD_OPENAI_PROJECT_ID`; the key is the one whose
     `redacted_value` matches `OPENAI_API_KEY`, or `SPEND_GUARD_OPENAI_KEY_ID`.
   No match, several matches or an API error: nothing is disabled at the
   provider, and the alert says to do it by hand.
3. One alert (`provider_kill_switch`, log + Sentry + email) with the trigger,
   the key id and name that was disabled (never the key or its hint), and the
   restore steps.

With the switch off, a trigger only adds a line to the gap alert saying that
nothing was disabled.

**Restore:** find where the spend came from (provider console, usage by key),
create a new provider key, set `ANTHROPIC_API_KEY` / `OPENAI_API_KEY`, deploy,
then `POST /admin/spend-guard/provider-stops/{provider}/clear` (admin; body
`{"rearm_after_hours": <n>}` optional). The switch then stays disarmed for that
provider for `SPEND_GUARD_KILL_REARM_HOURS` (default 24), because the 24h
windows still contain the spend that tripped it. `GET /admin/spend-guard`
lists the stops.

**False positives.** Gatewayz's own provider calls that are not in
`chat_completion_requests` (health sweeps, model tests, requests whose model
could not be resolved) count toward the gap. Check the gap on
`GET /admin/spend-guard` for a few days before turning the switch on, and set
`SPEND_GUARD_KILL_GAP_USD` above the normal background gap.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SPEND_GUARD_ENABLED` | `true` | Run the job |
| `SPEND_GUARD_INTERVAL_MINUTES` | `15` | Run interval |
| `SPEND_GUARD_GAP_USD` | `5` | Provider gap threshold |
| `SPEND_GUARD_UNBACKED_USD` | `5` | Unbacked usage threshold per account per 24h |
| `SPEND_GUARD_UNBILLED_MIN_USD` | `0.01` | Unbilled usage threshold per account per 24h |
| `SPEND_GUARD_DEDUPE_HOURS` | `6` | Alert cooldown |
| `SPEND_GUARD_ALERT_EMAIL` | unset | Alert recipient; unset logs at ERROR only |
| `SPEND_GUARD_EXEMPT_USER_IDS` | empty | Comma-separated account ids never alerted or suspended |
| `SPEND_GUARD_AUTO_SUSPEND` | `false` | Deactivate API keys of accounts over the unbacked threshold |
| `ANTHROPIC_ADMIN_KEY` | unset | Anthropic Admin API key (`sk-ant-admin...`), Console > Settings > Admin keys. Cost reports and, with the kill switch, key deactivation |
| `OPENAI_ADMIN_KEY` | unset | OpenAI Admin key, platform settings > Organization > Admin keys. Cost reports and, with the kill switch, project key deletion |
| `SPEND_GUARD_KILL_SWITCH` | `false` | Disable the provider key and stop routing to it on a trigger |
| `SPEND_GUARD_KILL_GAP_USD` | `10` | Gap that triggers the kill switch |
| `SPEND_GUARD_KILL_REARM_HOURS` | `24` | Hold after an admin clears a stop |
| `SPEND_GUARD_DAILY_CEILING_ANTHROPIC_USD` | unset | Optional daily ceiling on Anthropic-reported spend |
| `SPEND_GUARD_DAILY_CEILING_OPENAI_USD` | unset | Optional daily ceiling on OpenAI-reported spend |
| `SPEND_GUARD_ANTHROPIC_KEY_ID` | unset | Anthropic key id (`apikey_...`) to deactivate; default: matched by hint |
| `SPEND_GUARD_OPENAI_PROJECT_ID` | unset | OpenAI project (`proj_...`) holding `OPENAI_API_KEY`; required for the OpenAI action |
| `SPEND_GUARD_OPENAI_KEY_ID` | unset | OpenAI project key id (`key_...`); default: matched by redacted value |

## Limits

- Provider cost data lags (Anthropic typically 4h, OpenAI daily), so a leak
  shows up hours after it starts, not minutes.
- Gatewayz provider cost is billed cost divided by the current
  `PRICING_MARKUP`; failover re-pricing or a markup change shifts it slightly.
- Provider calls Gatewayz makes outside customer requests (health sweeps,
  model tests) are not in `chat_completion_requests` and count toward the gap;
  the threshold absorbs them.
- Requests whose model could not be resolved are not written to
  `chat_completion_requests`; their spend also counts toward the gap.

## Provider accounts out of credit

When an upstream provider refuses a request because the Gatewayz account with it
is out of credit or over its spend limit (`is_provider_budget_error`, any reason
in `PROVIDER_BUDGET_REASONS`), `src/services/provider_budget_alerts.py`:

- records the event in `provider_budget_events` (provider, reason, first/last
  seen, occurrences, one model id) off the request path;
- sends a `provider_out_of_credit` alert through this alert channel
  (`SPEND_GUARD_ALERT` log line, Sentry, email to `SPEND_GUARD_ALERT_EMAIL`),
  once per provider per hour via `spend_guard_claim_alert`. If
  `SPEND_GUARD_ALERT_EMAIL` is unset, the email goes to the ops recipients
  instead (`OPS_ALERT_EMAIL`, else active admin staff).

The caller gets a terminal 402 whose `error.action` is
`{"type": "notify_admins", "endpoint": "/v1/support/topup-request", "method": "POST"}`
(OpenAI and Anthropic envelopes, and the mid-stream SSE error).

| Endpoint | Auth | What it does |
|---|---|---|
| `POST /v1/support/topup-request` | user API key | Body `{provider?, model?, message? (<=500)}`. Emails `SPEND_GUARD_ALERT_EMAIL` (reply-to the user). 1 per user per provider per hour, 10 per user per day (`claim_provider_topup_request`). Returns `{"success": true, "notified": bool}` |
| `GET /admin/provider-outages` | admin | Open outages in the last `window_hours` (default 24), grouped by provider |
| `POST /admin/provider-outages/{provider}/clear` | admin | After a top-up: marks the provider's rows cleared and re-arms its alert |

Migration: `20261201150000_provider_outages_topup_requests.sql`.
