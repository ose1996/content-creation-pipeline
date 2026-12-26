-- The Strategist: the admin's words become tested skill changes that only the admin accepts (ADR-0015).
SET LOCAL ROLE cards_owner;

-- What the admin said, exactly as said: with a redo or a drop, a reply to a proposal, or a rule stated on its own.
CREATE TABLE cards.feedback (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('redo', 'drop', 'rule', 'reply')),
    words text NOT NULL CHECK (btrim(words) <> ''),
    card_id bigint REFERENCES cards.cards(id),
    version integer,
    punch_id bigint UNIQUE REFERENCES cards.punches(id),
    proposal_id bigint,
    via text NOT NULL,
    run_id bigint REFERENCES cards.runs(id),   -- the Strategist run that took it; null: not taken yet
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL
);

-- One proposed change to one skill, how it did when tried, and what the admin decided.
CREATE TABLE cards.proposals (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES cards.runs(id),
    skill text NOT NULL,                -- as profile.skills names it: a private skill or the pack's notes for a role
    old_text text NOT NULL,
    new_text text NOT NULL,
    why text NOT NULL CHECK (btrim(why) <> ''),
    covers bigint[] NOT NULL,           -- the feedback it answers
    state text DEFAULT 'trying' NOT NULL
        CHECK (state IN ('trying', 'tried', 'failed', 'accepted', 'declined', 'applied', 'rollback_asked', 'rolled_back')),
    trial jsonb,                        -- per clip: the old and the new version, the checks and the Critic's verdict
    cost_usd numeric,
    version_before text,
    version_after text,
    created_at timestamptz DEFAULT clock_timestamp() NOT NULL,
    decided_at timestamptz,
    applied_at timestamptz,
    rollback_offered_at timestamptz
);
ALTER TABLE cards.feedback ADD FOREIGN KEY (proposal_id) REFERENCES cards.proposals(id);

ALTER TABLE cards.messages ADD COLUMN proposal_id bigint REFERENCES cards.proposals(id),
    DROP CONSTRAINT messages_kind_check, ADD CONSTRAINT messages_kind_check CHECK (kind IN ('clip', 'alert', 'proposal'));

ALTER TABLE cards.events DROP CONSTRAINT events_type_check, ADD CONSTRAINT events_type_check CHECK (type = ANY (ARRAY[
    'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready',
    'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved',
    'copy.revised', 'card.stuck', 'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed',
    'cap.reached', 'checkin.needed', 'footage.needed', 'post.retry', 'feedback.received', 'proposal.made', 'proposal.tried']));

-- The trial is code, not AI: it runs the Editor and the Critic in a copy that is thrown away afterwards.
INSERT INTO cards.roles (name, ai, renders) VALUES ('trial', false, true);
ALTER TABLE cards.settings ADD COLUMN proposal_usd numeric DEFAULT 15 NOT NULL CHECK (proposal_usd > 0);

-- A Strategist or trial run works on no one video and no card.
ALTER TABLE cards.runs ALTER COLUMN source_id DROP NOT NULL,
    DROP CONSTRAINT runs_card_check,
    ADD CONSTRAINT runs_card_check CHECK (agent IN ('producer', 'second_look', 'strategist', 'trial') OR card_id IS NOT NULL),
    ADD CONSTRAINT runs_source_check CHECK (agent IN ('strategist', 'trial') OR source_id IS NOT NULL);
