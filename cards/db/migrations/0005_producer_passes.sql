-- The second look becomes a pass of the Producer (ADR-0010). Its own role stays, retired, so that earlier runs keep their history.
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.roles ADD COLUMN retired boolean DEFAULT false NOT NULL;
UPDATE cards.roles SET retired = true WHERE name = 'second_look';
ALTER TABLE cards.runs ADD COLUMN pass text;   -- which of its role's passes a run does; null: the role's main work
