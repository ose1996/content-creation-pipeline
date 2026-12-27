-- The daily cleanup is gone; an upload or a decision starts the tidying instead (ADR-0022).
SET LOCAL ROLE cards_owner;

DELETE FROM cards.chores WHERE name = 'cleanup';

ALTER TABLE cards.events DROP CONSTRAINT events_type_check, ADD CONSTRAINT events_type_check CHECK (type = ANY (ARRAY[
    'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready',
    'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved',
    'copy.revised', 'card.stuck', 'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed',
    'cap.reached', 'checkin.needed', 'footage.needed', 'post.retry', 'feedback.received', 'proposal.made', 'proposal.tried', 'clip.uploaded']));
