-- Bootstrap v1. Historical daily data, selected excerpts and EDGAR must never mix.
CREATE TABLE IF NOT EXISTS inbox (
    source text NOT NULL CHECK (source IN ('examples','edgar')),
    accession text NOT NULL CHECK (accession ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'),
    discovered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    archive_cik text,
    raw bytea,
    digest text,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','processed','failed')),
    attempts integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT now(),
    error text,
    PRIMARY KEY (source,accession),
    CHECK ((raw IS NULL) = (digest IS NULL)),
    CHECK (raw IS NOT NULL OR (source='edgar' AND archive_cik IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ready_idx ON inbox (available_at,discovered_at) WHERE state='pending';

CREATE TABLE IF NOT EXISTS filings (
    source text NOT NULL,
    accession text NOT NULL,
    issuer text NOT NULL,
    accepted_at timestamptz NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    form text NOT NULL,
    evidence jsonb NOT NULL,
    PRIMARY KEY (source,accession),
    FOREIGN KEY (source,accession) REFERENCES inbox
);
CREATE INDEX IF NOT EXISTS filings_timeline ON filings (source,issuer,accepted_at,accession);

-- One immutable list of episodes per issuer revision, including empty lists.
-- An out-of-order arrival adds a revision rather than changing past snapshots.
CREATE TABLE IF NOT EXISTS revisions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source text NOT NULL CHECK (source IN ('examples','edgar','study-2025')),
    issuer text NOT NULL,
    rule_version text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    cause text NOT NULL,
    review_required boolean NOT NULL,
    UNIQUE (source,issuer,rule_version,cause)
);
CREATE INDEX IF NOT EXISTS revision_idx ON revisions (source,rule_version,issuer,id DESC);

-- The rule behind the decisions in filings.evidence. Earlier databases recorded it
-- only on the revision that each filing caused.
ALTER TABLE filings ADD COLUMN IF NOT EXISTS rule_version text;
UPDATE filings f SET rule_version=(
    SELECT r.rule_version FROM revisions r
    WHERE r.source=f.source AND r.issuer=f.issuer AND r.cause=f.accession
    ORDER BY r.id DESC LIMIT 1
) WHERE rule_version IS NULL;
ALTER TABLE filings ALTER COLUMN rule_version SET NOT NULL;
CREATE INDEX IF NOT EXISTS filings_rule ON filings (rule_version,source,issuer);
CREATE TABLE IF NOT EXISTS episodes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    revision bigint NOT NULL REFERENCES revisions,
    ticker text NOT NULL,
    filed date NOT NULL,
    accepted_at timestamptz,
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS episodes_revision ON episodes (revision);
CREATE INDEX IF NOT EXISTS episodes_order ON episodes (filed DESC,id DESC);
CREATE TABLE IF NOT EXISTS studies (
    source text NOT NULL,
    rule_version text NOT NULL,
    digest text NOT NULL,
    summary jsonb NOT NULL,
    PRIMARY KEY (source,rule_version)
);
CREATE OR REPLACE VIEW current_revisions AS
    SELECT DISTINCT ON (source,rule_version,issuer) * FROM revisions
    ORDER BY source,rule_version,issuer,id DESC;

CREATE TABLE IF NOT EXISTS discoveries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL,
    completed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    seen integer NOT NULL,
    added integer NOT NULL
);

-- The same accession can be indexed under both an issuer and several reporters.
CREATE TABLE IF NOT EXISTS daily_members (
    filing_day date NOT NULL,
    accession text NOT NULL,
    PRIMARY KEY (filing_day, accession)
);

CREATE TABLE IF NOT EXISTS monitor_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    status text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    next_check timestamptz
);
CREATE INDEX IF NOT EXISTS filings_edgar_day ON filings ((evidence->>'filed'))
WHERE source='edgar';
