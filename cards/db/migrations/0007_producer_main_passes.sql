-- The Producer's main work in passes: picture, words, match, then the review that makes the cards (ADR-0016).
SET LOCAL ROLE cards_owner;

-- What the picture pass saw in a video, with times. The Editor reads it too.
CREATE TABLE cards.seen (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES cards.sources(id),
    start_s numeric NOT NULL CHECK (start_s >= 0),
    end_s numeric NOT NULL,
    kind text REFERENCES cards.footage_kinds(name),   -- null: none of the pack's kinds, such as talking to the camera
    view text,
    what text NOT NULL CHECK (btrim(what) <> ''),
    people text DEFAULT '' NOT NULL,
    sound text DEFAULT '' NOT NULL,
    run_id bigint NOT NULL REFERENCES cards.runs(id),
    CHECK (end_s > start_s)
);
CREATE INDEX seen_source ON cards.seen (source_id, start_s);

-- A moment the words pass found. Only the review makes it a card, sets it aside or drops it.
CREATE TABLE cards.candidates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES cards.sources(id),
    label text NOT NULL,
    start_s numeric NOT NULL CHECK (start_s >= 0),
    end_s numeric NOT NULL,
    point text NOT NULL,
    plan jsonb DEFAULT '{}' NOT NULL,          -- hook, stay, type, question, weak, stretches: as the words pass gave them
    footage jsonb DEFAULT '[]' NOT NULL,       -- from the match pass: library footage for it, with what each is for
    match_note text,
    run_id bigint NOT NULL REFERENCES cards.runs(id),
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    CHECK (end_s > start_s)
);

-- Which passes are done for a video. The review is the Producer's main run, and producer_done_at says when it is done.
CREATE TABLE cards.passes_done (
    source_id bigint NOT NULL REFERENCES cards.sources(id),
    pass text NOT NULL CHECK (pass IN ('picture', 'words', 'match')),
    run_id bigint NOT NULL REFERENCES cards.runs(id),
    note text NOT NULL,
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    PRIMARY KEY (source_id, pass)
);
