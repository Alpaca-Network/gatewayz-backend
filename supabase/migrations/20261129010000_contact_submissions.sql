-- contact_submissions: leads from the gatewayz.ai contact and yield forms,
-- written by POST /v1/contact (src/routes/contact.py) with the service role.
--
-- Why: the forms used to post to a send-contact-email edge function in the
-- beta-landing's Lovable-hosted Supabase project, which Gatewayz cannot
-- administer (no access to its secrets, so it never had a Resend key and no
-- lead was ever emailed). Leads now live in the Gatewayz project.
--
-- Idempotent: the table may already exist (20261128120000 guarded for it).
-- Every column is added with IF NOT EXISTS so an older shape is upgraded in place.

CREATE TABLE IF NOT EXISTS public.contact_submissions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.contact_submissions
    ADD COLUMN IF NOT EXISTS first_name text,
    ADD COLUMN IF NOT EXISTS last_name text,
    ADD COLUMN IF NOT EXISTS email text,
    ADD COLUMN IF NOT EXISTS company text,
    ADD COLUMN IF NOT EXISTS subject text,
    ADD COLUMN IF NOT EXISTS message text,
    ADD COLUMN IF NOT EXISTS page_url text,
    ADD COLUMN IF NOT EXISTS user_agent text,
    -- sha256 of the client IP: enough for per-IP rate limits, not a stored IP.
    ADD COLUMN IF NOT EXISTS ip_hash text,
    ADD COLUMN IF NOT EXISTS source text,
    ADD COLUMN IF NOT EXISTS email_sent boolean,
    ADD COLUMN IF NOT EXISTS email_error text;

CREATE INDEX IF NOT EXISTS contact_submissions_created_at_idx
    ON public.contact_submissions (created_at DESC);
CREATE INDEX IF NOT EXISTS contact_submissions_email_created_idx
    ON public.contact_submissions (email, created_at DESC);
CREATE INDEX IF NOT EXISTS contact_submissions_ip_hash_created_idx
    ON public.contact_submissions (ip_hash, created_at DESC);

-- Service role only: RLS on with no policies, and no grants to browser roles.
ALTER TABLE public.contact_submissions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.contact_submissions FROM anon, authenticated;
