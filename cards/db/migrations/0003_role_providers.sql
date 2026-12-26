-- Which provider runs each role's model, and which one ran each job (ADR-0013).
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.role_models ADD COLUMN provider text NOT NULL DEFAULT 'claude_code';
ALTER TABLE cards.runs ADD COLUMN provider text;
ALTER TABLE cards.inference ADD COLUMN provider text;
DROP FUNCTION IF EXISTS cards.set_model(text, text);   -- it gains the provider; the new one is in functions/runs.sql
