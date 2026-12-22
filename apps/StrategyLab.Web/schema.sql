-- Apply once to each dedicated database as the database owner.
BEGIN;
CREATE TABLE IF NOT EXISTS public.search_result (
    fingerprint text PRIMARY KEY CHECK (length(fingerprint) = 64),
    digest text NOT NULL UNIQUE CHECK (length(digest) = 64),
    variants integer NOT NULL CHECK (variants BETWEEN 1 AND 160),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS public.search_job (
    id uuid PRIMARY KEY,
    spec jsonb NOT NULL,
    dataset text NOT NULL CHECK (length(dataset) = 64),
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','completed','cancelled','failed')),
    progress integer NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    attempts integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    lease uuid,
    error text,
    fingerprint text REFERENCES public.search_result(fingerprint),
    CHECK ((state = 'completed') = (fingerprint IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS search_one_active ON public.search_job ((1))
    WHERE state IN ('running','queued');
CREATE INDEX IF NOT EXISTS search_recent ON public.search_job (created_at DESC);
COMMIT;
