-- What the Publisher would post, while posting is off (ADR-0018). Its own table: nothing here is a post, and nothing here is ever sent.
SET LOCAL ROLE cards_owner;

CREATE TABLE cards.dry_runs (
    card_id bigint NOT NULL,
    version integer NOT NULL,
    posts jsonb NOT NULL,                    -- per platform: what would be sent, and what is wrong with it
    run_id bigint NOT NULL REFERENCES cards.runs(id),
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    PRIMARY KEY (card_id, version),
    FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version)
);

-- The system's own nudge to look at when posts did well, beside the admin's words.
ALTER TABLE cards.feedback DROP CONSTRAINT feedback_kind_check,
    ADD CONSTRAINT feedback_kind_check CHECK (kind IN ('redo', 'drop', 'rule', 'reply', 'timing'));
