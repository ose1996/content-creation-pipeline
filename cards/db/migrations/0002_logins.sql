-- Every login and, for the admin's, where a decision came from (ADR-0008). Setup fills it from cards/db/logins.json.
SET LOCAL ROLE cards_owner;

CREATE TABLE cards.logins (
    name text PRIMARY KEY,
    about text NOT NULL,
    decides_as text   -- set for a login the admin decides through: the terminal or Telegram
);
