-- The lead asks the admin something on Telegram; the answer is only recorded (ADR-0029).
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.messages
    DROP CONSTRAINT messages_kind_check, ADD CONSTRAINT messages_kind_check CHECK (kind IN ('clip', 'alert', 'proposal', 'review', 'question', 'lead')),
    ADD CONSTRAINT messages_lead_check CHECK (kind <> 'lead' OR reason IS NOT NULL);
