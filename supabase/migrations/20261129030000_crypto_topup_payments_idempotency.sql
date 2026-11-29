-- Stablecoin top-ups write a completed payments row (payment_method 'crypto')
-- once their credit is added, so they show in payment history and admin
-- revenue like card top-ups (src/db/payments.py record_crypto_payment).
--
-- One row per claim: the claim's credit_request_id (the credit_transactions
-- request_id of the grant) is stored in metadata and made unique here, so a
-- retried or concurrent claim cannot write a second payments row.
--
-- payments.payment_method is a free varchar(50) with no check constraint, so
-- 'crypto' needs no constraint change. No existing row has payment_method
-- 'crypto', so the index builds on an empty partial set.
--
-- Additive and idempotent. Down (manual):
--   drop index if exists public.uq_payments_crypto_credit_request;

create unique index if not exists uq_payments_crypto_credit_request
  on public.payments ((metadata ->> 'credit_request_id'))
  where payment_method = 'crypto';
