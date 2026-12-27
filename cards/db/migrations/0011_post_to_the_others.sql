-- A clip that only some platforms take can go to the others (ADR-0024).
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.messages ADD COLUMN fits jsonb;      -- for a held clip: the platforms nothing is wrong with
DROP FUNCTION IF EXISTS cards.post_held(text, bigint, integer, text);      -- it now also says which platforms are fine
