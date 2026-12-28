-- A restricted topic may also be talked about in a video where none of these kinds was seen (ADR-0026).
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.topics ADD COLUMN away_from text[] DEFAULT '{}' NOT NULL;
