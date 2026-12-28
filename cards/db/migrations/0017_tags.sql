-- Who else is in a clip, and what the admin wants them tagged as (ADR-0036). platform and handle are null when they are not to be tagged.
SET LOCAL ROLE cards_owner;

CREATE TABLE cards.tags (
    source_id bigint NOT NULL REFERENCES cards.sources (id),
    who text NOT NULL CHECK (btrim(who) <> ''),
    platform text,
    handle text CHECK (handle ~ '^[A-Za-z0-9._-]{1,40}$'),
    saved_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CHECK ((platform IS NULL) = (handle IS NULL)),
    UNIQUE NULLS NOT DISTINCT (source_id, who, platform)
);
