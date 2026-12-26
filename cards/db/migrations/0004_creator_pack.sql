-- The engine's general ideas, filled in by the creator pack at every setup (ADR-0009): footage kinds, restricted topics, which
-- footage a video type opens on, and how fresh that footage must be.
SET LOCAL ROLE cards_owner;

CREATE TABLE cards.footage_kinds (
    name text PRIMARY KEY,
    about text DEFAULT '' NOT NULL,
    views text[],                          -- the sides the Labeler names for this kind, if any
    keep boolean DEFAULT false NOT NULL,   -- cleanup never removes footage of this kind
    dated boolean DEFAULT false NOT NULL,  -- its day matters: without the camera's date it has none until the admin gives it
    retired boolean DEFAULT false NOT NULL
);
INSERT INTO cards.footage_kinds (name) SELECT DISTINCT kind FROM cards.footage UNION SELECT 'other';
ALTER TABLE cards.footage DROP CONSTRAINT footage_kind_check, DROP CONSTRAINT footage_view_check,
    ADD CONSTRAINT footage_kind_fkey FOREIGN KEY (kind) REFERENCES cards.footage_kinds(name);

CREATE TABLE cards.topics (
    name text PRIMARY KEY,
    kinds text[] DEFAULT '{}' NOT NULL,          -- footage it may be talked about over
    voiceover boolean DEFAULT false NOT NULL     -- and in a voiceover
);

ALTER TABLE cards.video_types
    ADD COLUMN opener text NOT NULL DEFAULT 'never' CHECK (opener IN ('always', 'may', 'subject', 'never')),
    ADD COLUMN topic text REFERENCES cards.topics(name);
UPDATE cards.video_types SET opener = CASE physique WHEN 'opens' THEN 'always' WHEN 'optional' THEN 'may' ELSE 'subject' END;
ALTER TABLE cards.video_types DROP COLUMN physique, DROP COLUMN food;

ALTER TABLE cards.settings
    ADD COLUMN opener_kind text REFERENCES cards.footage_kinds(name),
    ADD COLUMN opener_days integer DEFAULT 7 NOT NULL CHECK (opener_days > 0),
    ADD COLUMN opener_missing text DEFAULT 'There is no recent footage to open on' NOT NULL;

UPDATE cards.cards SET plan = plan - 'physique' - 'physique_why'
       || jsonb_strip_nulls(jsonb_build_object('opener', plan -> 'physique', 'opener_why', plan -> 'physique_why'))
 WHERE plan ? 'physique';

ALTER TABLE cards.events DROP CONSTRAINT events_type_check, ADD CONSTRAINT events_type_check CHECK (type = ANY (ARRAY[
    'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready',
    'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved',
    'copy.revised', 'card.stuck', 'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed',
    'cap.reached', 'checkin.needed', 'footage.needed', 'post.retry']));   -- checkin.needed: earlier events, kept as they were
