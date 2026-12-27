-- What the admin is told and asked (ADR-0023): a summary of each video, and questions about something on the shelf.
SET LOCAL ROLE cards_owner;

ALTER TABLE cards.shelf ADD COLUMN question text, ADD COLUMN answer text;      -- the Producer's question to the admin about it, and their words
ALTER TABLE cards.messages ADD COLUMN source_id bigint REFERENCES cards.sources(id), ADD COLUMN shelf_id bigint REFERENCES cards.shelf(id),
    DROP CONSTRAINT messages_kind_check, ADD CONSTRAINT messages_kind_check CHECK (kind IN ('clip', 'alert', 'proposal', 'review', 'question')),
    ADD CONSTRAINT messages_about_check CHECK ((kind <> 'review' OR source_id IS NOT NULL) AND (kind <> 'question' OR shelf_id IS NOT NULL));

ALTER TABLE cards.events DROP CONSTRAINT events_type_check, ADD CONSTRAINT events_type_check CHECK (type = ANY (ARRAY[
    'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready',
    'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved',
    'copy.revised', 'card.stuck', 'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed',
    'cap.reached', 'checkin.needed', 'footage.needed', 'post.retry', 'feedback.received', 'proposal.made', 'proposal.tried', 'clip.uploaded',
    'source.reviewed', 'shelf.question']));
