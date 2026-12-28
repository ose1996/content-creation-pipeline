-- Only the pipeline asks the admin on Telegram, so the lead's own questions go again (ADR-0029, withdrawn).
SET LOCAL ROLE cards_owner;

DROP FUNCTION IF EXISTS cards.lead_ask(text);
DELETE FROM cards.messages WHERE kind = 'lead';
ALTER TABLE cards.messages
    DROP CONSTRAINT messages_lead_check,
    DROP CONSTRAINT messages_kind_check, ADD CONSTRAINT messages_kind_check CHECK (kind IN ('clip', 'alert', 'proposal', 'review', 'question'));
