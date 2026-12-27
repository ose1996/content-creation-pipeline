-- A clip that only makes sense for a while is posted before that is over (ADR-0025).
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.cards ADD COLUMN post_by date, ADD COLUMN post_by_why text, ADD COLUMN post_by_told boolean DEFAULT false NOT NULL,
    ADD CONSTRAINT cards_post_by_check CHECK (post_by IS NULL OR btrim(post_by_why) <> '');
ALTER TABLE cards.shelf ADD COLUMN use_by_why text;
DROP FUNCTION IF EXISTS cards.second_look(text, text, text, numeric, numeric, text);      -- it can now give a date too
