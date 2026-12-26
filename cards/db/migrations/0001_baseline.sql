-- The schema as it was after migrations 0001 to 0012 (ADR-0012): tables, constraints, indexes and the rows every database starts
-- with. Functions, views, triggers and grants are in ../functions and are applied after the migrations at every setup.
-- Runs as the database superuser; cards_owner, which cannot log in, owns everything (ADR-0008).

CREATE SCHEMA cards AUTHORIZATION cards_owner;
SET LOCAL ROLE cards_owner;

CREATE TABLE cards.cards (
    id bigint GENERATED ALWAYS AS IDENTITY,
    source_id bigint NOT NULL,
    brief_id bigint NOT NULL,
    label text NOT NULL,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    point text NOT NULL,
    current_version integer DEFAULT 1 NOT NULL,
    step integer NOT NULL,   -- the step that is open now
    status text DEFAULT 'open' NOT NULL,
    stuck_owner text,
    stuck_reason text,
    redo_limit_hit boolean DEFAULT false NOT NULL,   -- stuck because the checks and Critic used both redos
    replaces bigint,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    type text DEFAULT 'live_moment' NOT NULL,
    plan jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT cards_check CHECK ((end_s > start_s)),
    CONSTRAINT cards_check1 CHECK (((status = 'stuck') = (stuck_owner IS NOT NULL))),
    CONSTRAINT cards_check2 CHECK (((status = 'stuck') = (stuck_reason IS NOT NULL))),
    CONSTRAINT cards_check3 CHECK (((status = 'stuck') OR (NOT redo_limit_hit))),
    CONSTRAINT cards_label_check CHECK ((btrim(label) <> '')),
    CONSTRAINT cards_point_check CHECK ((btrim(point) <> '')),
    CONSTRAINT cards_start_s_check CHECK ((start_s >= (0)::numeric)),
    CONSTRAINT cards_status_check CHECK ((status = ANY (ARRAY['open', 'held', 'stuck', 'dropped', 'shelved', 'posted']))),
    CONSTRAINT cards_stuck_owner_check CHECK ((stuck_owner = ANY (ARRAY['admin', 'producer', 'system']))),
    CONSTRAINT cards_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.runs (
    id bigint GENERATED ALWAYS AS IDENTITY,
    agent text NOT NULL,
    source_id bigint NOT NULL,
    card_id bigint,
    version integer,
    brief_id bigint NOT NULL,
    session_id text,
    token_hash text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    started_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    ended_at timestamp with time zone,
    exit_status text,
    cost_usd numeric,
    log_path text,
    event_id bigint,
    step integer,
    model text,
    model_used text,
    skills text,
    turns integer,
    CONSTRAINT runs_card_check CHECK (((agent = ANY (ARRAY['producer', 'second_look'])) OR (card_id IS NOT NULL))),
    CONSTRAINT runs_check CHECK (((card_id IS NULL) = (version IS NULL))),
    CONSTRAINT runs_pkey PRIMARY KEY (id),
    CONSTRAINT runs_token_hash_key UNIQUE (token_hash)
);

CREATE TABLE cards.shelf (
    id bigint GENERATED ALWAYS AS IDENTITY,
    source_id bigint NOT NULL,
    card_id bigint,   -- set when a card was shelved, not only a moment
    kind text NOT NULL,
    label text NOT NULL,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    point text DEFAULT '' NOT NULL,
    type text NOT NULL,
    reason text NOT NULL,
    tried text DEFAULT '' NOT NULL,
    rescue text DEFAULT '' NOT NULL,
    use_by date,   -- for a line that stops being true, such as "next year"
    state text DEFAULT 'shelved' NOT NULL,
    look text,   -- one second look; null when none is due
    look_note text,
    added_by text NOT NULL,
    run_id bigint,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    returned_card bigint,
    CONSTRAINT shelf_check CHECK ((end_s > start_s)),
    CONSTRAINT shelf_kind_check CHECK ((kind = ANY (ARRAY['clip', 'live_audio', 'footage']))),
    CONSTRAINT shelf_label_check CHECK ((btrim(label) <> '')),
    CONSTRAINT shelf_look_check CHECK ((look = ANY (ARRAY['waiting', 'agreed', 'make', 'failed']))),
    CONSTRAINT shelf_reason_check CHECK ((btrim(reason) <> '')),
    CONSTRAINT shelf_state_check CHECK ((state = ANY (ARRAY['shelved', 'dropped', 'returned']))),
    CONSTRAINT shelf_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.sources (
    id bigint GENERATED ALWAYS AS IDENTITY,
    path text NOT NULL,
    content_hash text NOT NULL,
    duration_s numeric NOT NULL,
    transcript_path text,
    received_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    producer_done_at timestamp with time zone,
    producer_note text,
    failed_reason text,
    kind text DEFAULT 'live' NOT NULL,
    filmed_at timestamp with time zone,
    origin jsonb DEFAULT '{}'::jsonb NOT NULL,
    labeled_at timestamp with time zone,
    label_tries integer DEFAULT 0 NOT NULL,
    CONSTRAINT sources_content_hash_check CHECK ((content_hash ~ '^[0-9a-f]{64}$')),
    CONSTRAINT sources_duration_s_check CHECK ((duration_s > (0)::numeric)),
    CONSTRAINT sources_kind_check CHECK ((kind = ANY (ARRAY['live', 'talking_head', 'voiceover', 'broll']))),
    CONSTRAINT sources_content_hash_key UNIQUE (content_hash),
    CONSTRAINT sources_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.account_results (
    platform text NOT NULL,
    day date NOT NULL,
    numbers jsonb NOT NULL,
    taken_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT account_results_pkey PRIMARY KEY (platform, day)
);

CREATE TABLE cards.arrivals (
    drive_id text NOT NULL,
    folder text NOT NULL,
    name text NOT NULL,
    size bigint,
    state text NOT NULL,
    source_id bigint,
    error text,
    tries integer DEFAULT 1 NOT NULL,
    seen_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT arrivals_state_check CHECK ((state = ANY (ARRAY['done', 'failed']))),
    CONSTRAINT arrivals_pkey PRIMARY KEY (drive_id)
);

CREATE TABLE cards.briefs (
    id bigint GENERATED ALWAYS AS IDENTITY,
    goal text NOT NULL,
    look_for text DEFAULT '' NOT NULL,
    avoid text DEFAULT '' NOT NULL,
    tone text DEFAULT '' NOT NULL,
    must_have text DEFAULT '' NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT briefs_goal_check CHECK ((btrim(goal) <> '')),
    CONSTRAINT briefs_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.card_stretches (
    card_id bigint NOT NULL,
    n integer NOT NULL,
    source_id bigint NOT NULL,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    use text NOT NULL,
    note text DEFAULT '' NOT NULL,
    CONSTRAINT card_stretches_check CHECK ((end_s > start_s)),
    CONSTRAINT card_stretches_start_s_check CHECK ((start_s >= (0)::numeric)),
    CONSTRAINT card_stretches_use_check CHECK ((use = ANY (ARRAY['voice', 'picture', 'both']))),
    CONSTRAINT card_stretches_pkey PRIMARY KEY (card_id, n)
);

CREATE TABLE cards.card_versions (
    card_id bigint NOT NULL,
    version integer NOT NULL,
    redo_scope text,   -- why this version exists; null for the first
    clip_path text,
    video_sha256 text,
    duration_s numeric,
    copy jsonb,
    copy_hash text,
    proposed_time timestamp with time zone,
    notes text,
    critic_not_satisfied text,   -- set when the Producer sends it to the admin past the Critic
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    edit_sha256 text,
    CONSTRAINT card_versions_duration_s_check CHECK ((duration_s > (0)::numeric)),
    CONSTRAINT card_versions_edit_sha256_check CHECK ((edit_sha256 ~ '^[0-9a-f]{64}$')),
    CONSTRAINT card_versions_redo_scope_check CHECK ((redo_scope = ANY (ARRAY['edit', 'copy', 'both']))),
    CONSTRAINT card_versions_version_check CHECK ((version >= 1)),
    CONSTRAINT card_versions_video_sha256_check CHECK ((video_sha256 ~ '^[0-9a-f]{64}$')),
    CONSTRAINT card_versions_card_id_video_sha256_copy_hash_edit_sha256_key UNIQUE (card_id, video_sha256, copy_hash, edit_sha256),
    CONSTRAINT card_versions_pkey PRIMARY KEY (card_id, version)
);

CREATE TABLE cards.chores (
    name text NOT NULL,
    started_at timestamp with time zone,
    ok_at timestamp with time zone,
    failures integer DEFAULT 0 NOT NULL,
    error text,
    note text,
    CONSTRAINT chores_pkey PRIMARY KEY (name)
);

CREATE TABLE cards.consumers (
    name text NOT NULL,
    CONSTRAINT consumers_pkey PRIMARY KEY (name)
);

CREATE TABLE cards.deliveries (
    event_id bigint NOT NULL,
    consumer text NOT NULL,
    state text DEFAULT 'pending' NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    lease_expires_at timestamp with time zone,
    last_error text,
    CONSTRAINT deliveries_state_check CHECK ((state = ANY (ARRAY['pending', 'leased', 'done', 'failed']))),
    CONSTRAINT deliveries_pkey PRIMARY KEY (event_id, consumer)
);

CREATE TABLE cards.events (
    id bigint GENERATED ALWAYS AS IDENTITY,
    type text NOT NULL,
    source_id bigint,
    card_id bigint,
    version integer,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT events_type_check CHECK ((type = ANY (ARRAY['source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready', 'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved', 'copy.revised', 'card.stuck', 'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed', 'cap.reached', 'checkin.needed', 'post.retry']))),
    CONSTRAINT events_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.footage (
    id bigint GENERATED ALWAYS AS IDENTITY,
    source_id bigint NOT NULL,
    kind text NOT NULL,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    label text DEFAULT '' NOT NULL,   -- the exercise, meal or pose
    view text,
    filmed_at timestamp with time zone,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,   -- outfit, weight from the file name, before or after training
    added_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT footage_check CHECK ((end_s > start_s)),
    CONSTRAINT footage_kind_check CHECK ((kind = ANY (ARRAY['physique', 'lift', 'meal', 'other']))),
    CONSTRAINT footage_start_s_check CHECK ((start_s >= (0)::numeric)),
    CONSTRAINT footage_view_check CHECK ((view = ANY (ARRAY['front', 'back', 'side']))),
    CONSTRAINT footage_pkey PRIMARY KEY (id),
    CONSTRAINT footage_source_id_kind_start_s_end_s_key UNIQUE (source_id, kind, start_s, end_s)
);

CREATE TABLE cards.inference (
    id bigint GENERATED ALWAYS AS IDENTITY,
    at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    role text NOT NULL,
    run_id bigint,
    source_id bigint,
    card_id bigint,
    version integer,
    model_asked text NOT NULL,
    model_used text,
    input_tokens bigint,
    output_tokens bigint,
    cache_read_tokens bigint,
    cache_write_tokens bigint,
    cost_usd numeric,
    turns integer,
    session_id text,
    transcript text,
    ended text NOT NULL,
    CONSTRAINT inference_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.lines (
    id bigint GENERATED ALWAYS AS IDENTITY,
    source_id bigint NOT NULL,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    words text NOT NULL,
    topic text,
    search tsvector GENERATED ALWAYS AS (to_tsvector('english'::regconfig, words)) STORED,
    CONSTRAINT lines_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.listener_status (
    only_row boolean DEFAULT true NOT NULL,
    beat_at timestamp with time zone NOT NULL,
    pid integer NOT NULL,
    CONSTRAINT listener_status_only_row_check CHECK (only_row),
    CONSTRAINT listener_status_pkey PRIMARY KEY (only_row)
);

CREATE TABLE cards.messages (
    id bigint GENERATED ALWAYS AS IDENTITY,
    kind text NOT NULL,
    event_id bigint,
    card_id bigint,
    version integer,
    reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    link text,   -- the clip on Drive, for this exact version
    sent_at timestamp with time zone,
    chat_message_id bigint,
    waiting jsonb,   -- what the admin's next words are for: {"for": "redo", "scope": "edit", "prompt": 12}
    answered_at timestamp with time zone,
    answer jsonb,
    failures integer DEFAULT 0 NOT NULL,
    last_error text,
    CONSTRAINT messages_check CHECK (((kind <> 'clip') OR ((card_id IS NOT NULL) AND (version IS NOT NULL)))),
    CONSTRAINT messages_kind_check CHECK ((kind = ANY (ARRAY['clip', 'alert']))),
    CONSTRAINT messages_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.pauses (
    id bigint GENERATED ALWAYS AS IDENTITY,
    kind text NOT NULL,
    model text,   -- for "model": only roles on this model wait
    reason text NOT NULL,
    started_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    retry_at timestamp with time zone NOT NULL,
    tries integer DEFAULT 1 NOT NULL,
    ended_at timestamp with time zone,
    CONSTRAINT pauses_kind_check CHECK ((kind = ANY (ARRAY['usage_limit', 'signed_out', 'outage', 'model', 'disk']))),
    CONSTRAINT pauses_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.posts (
    card_id bigint NOT NULL,
    platform text NOT NULL,
    version integer NOT NULL,
    state text NOT NULL,
    copy jsonb NOT NULL,
    scheduled_time timestamp with time zone NOT NULL,
    external_id text,
    live_url text,
    share_state text,
    last_response text,
    updated_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    attempts integer DEFAULT 1 NOT NULL,
    absent_at timestamp with time zone,
    absent_proof jsonb,
    CONSTRAINT posts_check CHECK (((state <> 'live') OR (live_url ~ '^https://'))),
    CONSTRAINT posts_platform_check CHECK ((platform = ANY (ARRAY['tiktok', 'youtube', 'instagram', 'facebook']))),
    CONSTRAINT posts_state_check CHECK ((state = ANY (ARRAY['sending', 'unclear', 'scheduled', 'live', 'failed']))),
    CONSTRAINT posts_pkey PRIMARY KEY (card_id, platform)
);

-- Everything on their profiles, whoever posted it, and one snapshot of its numbers a day. Missing numbers stay null.
CREATE TABLE cards.published (
    id bigint GENERATED ALWAYS AS IDENTITY,
    platform text NOT NULL,
    key text NOT NULL,   -- the platform's own id for the post
    url text NOT NULL,
    title text,
    caption text,
    posted_at timestamp with time zone,
    duration_s numeric,
    lesson text,
    card_id bigint,
    CONSTRAINT published_platform_check CHECK ((platform = ANY (ARRAY['tiktok', 'youtube', 'instagram', 'facebook']))),
    CONSTRAINT published_pkey PRIMARY KEY (id),
    CONSTRAINT published_platform_key_key UNIQUE (platform, key)
);

CREATE TABLE cards.punches (
    id bigint GENERATED ALWAYS AS IDENTITY,
    card_id bigint NOT NULL,
    version integer NOT NULL,
    step integer NOT NULL,
    actor text NOT NULL,
    via text NOT NULL,
    result text NOT NULL,
    scope text,
    proof jsonb DEFAULT '{}'::jsonb NOT NULL,
    reason text,
    run_id bigint,
    carried_from bigint,   -- a step carried forward from an earlier version
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT punches_result_check CHECK ((result = ANY (ARRAY['pass', 'redo', 'drop', 'stuck', 'hold', 'sent_anyway', 'shelve', 'would_send_back', 'no_review']))),
    CONSTRAINT punches_scope_check CHECK ((scope = ANY (ARRAY['edit', 'copy', 'both']))),
    CONSTRAINT punches_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.questions (
    id bigint GENERATED ALWAYS AS IDENTITY,
    card_id bigint NOT NULL,
    question text NOT NULL,
    at_s numeric,
    asked_by text NOT NULL,
    asked_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    answer text,
    answered_by text,
    answered_at timestamp with time zone,
    CONSTRAINT questions_question_check CHECK ((btrim(question) <> '')),
    CONSTRAINT questions_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.results (
    published_id bigint NOT NULL,
    day date NOT NULL,
    numbers jsonb NOT NULL,
    taken_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT results_pkey PRIMARY KEY (published_id, day)
);

CREATE TABLE cards.reversals (
    id bigint GENERATED ALWAYS AS IDENTITY,
    punch_id bigint NOT NULL,
    actor text NOT NULL,
    via text NOT NULL,
    reason text,
    created_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT reversals_pkey PRIMARY KEY (id),
    CONSTRAINT reversals_punch_id_key UNIQUE (punch_id)
);

-- The newest row of a role is its model. Only the admin adds one, and old ones stay as history.
CREATE TABLE cards.role_models (
    id bigint GENERATED ALWAYS AS IDENTITY,
    role text NOT NULL,
    model text NOT NULL,
    set_by text NOT NULL,
    set_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT role_models_model_check CHECK ((btrim(model) <> '')),
    CONSTRAINT role_models_pkey PRIMARY KEY (id)
);

CREATE TABLE cards.roles (
    name text NOT NULL,
    ai boolean NOT NULL,
    renders boolean DEFAULT false NOT NULL,
    CONSTRAINT roles_pkey PRIMARY KEY (name)
);

-- Both stay false until the admin changes them. No function changes them in this phase.
CREATE TABLE cards.settings (
    only_row boolean DEFAULT true NOT NULL,
    posting_enabled boolean DEFAULT false NOT NULL,
    auto_approve boolean DEFAULT false NOT NULL,
    critic_may_send_back boolean DEFAULT false NOT NULL,   -- The admin decides this after enough agreement. No function changes it
    daily_runs integer DEFAULT 40 NOT NULL,
    shelve_after interval DEFAULT '3 days'::interval NOT NULL,
    CONSTRAINT settings_daily_runs_check CHECK ((daily_runs > 0)),
    CONSTRAINT settings_only_row_check CHECK (only_row),
    CONSTRAINT settings_pkey PRIMARY KEY (only_row)
);

CREATE TABLE cards.steps (
    step integer NOT NULL,
    name text NOT NULL,
    actor text NOT NULL,
    proof text NOT NULL,
    CONSTRAINT steps_step_check CHECK (((step >= 1) AND (step <= 7))),
    CONSTRAINT steps_pkey PRIMARY KEY (step)
);

CREATE TABLE cards.telegram_owner (
    only_one boolean DEFAULT true NOT NULL,
    user_id bigint NOT NULL,
    chat_id bigint NOT NULL,
    claimed_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT telegram_owner_only_one_check CHECK (only_one),
    CONSTRAINT telegram_owner_pkey PRIMARY KEY (only_one)
);

CREATE TABLE cards.uses (
    card_id bigint NOT NULL,
    version integer NOT NULL,
    source_id bigint NOT NULL,
    footage_id bigint,
    start_s numeric NOT NULL,
    end_s numeric NOT NULL,
    how text NOT NULL,
    used_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT uses_how_check CHECK ((how = ANY (ARRAY['voice', 'picture'])))
);

CREATE TABLE cards.video_types (
    name text NOT NULL,
    about text NOT NULL,
    physique text NOT NULL,   -- opens: always starts on their physique
    food boolean DEFAULT false NOT NULL,
    retired boolean DEFAULT false NOT NULL,
    CONSTRAINT video_types_physique_check CHECK ((physique = ANY (ARRAY['opens', 'optional', 'subject']))),
    CONSTRAINT video_types_pkey PRIMARY KEY (name)
);

CREATE INDEX deliveries_consumer_state_event_id_idx ON cards.deliveries USING btree (consumer, state, event_id);

CREATE INDEX events_card_id_id_idx ON cards.events USING btree (card_id, id);

CREATE INDEX inference_at_idx ON cards.inference USING btree (at);

CREATE INDEX lines_search_idx ON cards.lines USING gin (search);

CREATE INDEX lines_source_id_start_s_idx ON cards.lines USING btree (source_id, start_s);

CREATE UNIQUE INDEX messages_card_id_version_idx ON cards.messages USING btree (card_id, version) WHERE (kind = 'clip');

CREATE UNIQUE INDEX messages_event_id_idx ON cards.messages USING btree (event_id) WHERE (event_id IS NOT NULL);

CREATE UNIQUE INDEX one_replacement ON cards.cards USING btree (replaces) WHERE (replaces IS NOT NULL);

CREATE INDEX punches_card_id_version_step_idx ON cards.punches USING btree (card_id, version, step);

CREATE INDEX runs_event_id_idx ON cards.runs USING btree (event_id);

CREATE INDEX uses_source_id_idx ON cards.uses USING btree (source_id);

ALTER TABLE ONLY cards.arrivals ADD CONSTRAINT arrivals_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.card_stretches ADD CONSTRAINT card_stretches_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.card_stretches ADD CONSTRAINT card_stretches_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.card_versions ADD CONSTRAINT card_versions_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.cards ADD CONSTRAINT cards_brief_id_fkey FOREIGN KEY (brief_id) REFERENCES cards.briefs(id);

ALTER TABLE ONLY cards.cards ADD CONSTRAINT cards_replaces_fkey FOREIGN KEY (replaces) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.cards ADD CONSTRAINT cards_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.cards ADD CONSTRAINT cards_step_fkey FOREIGN KEY (step) REFERENCES cards.steps(step);

ALTER TABLE ONLY cards.cards ADD CONSTRAINT cards_type_fkey FOREIGN KEY (type) REFERENCES cards.video_types(name);

ALTER TABLE ONLY cards.deliveries ADD CONSTRAINT deliveries_event_id_fkey FOREIGN KEY (event_id) REFERENCES cards.events(id);

ALTER TABLE ONLY cards.events ADD CONSTRAINT events_card_id_version_fkey FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version);

ALTER TABLE ONLY cards.events ADD CONSTRAINT events_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.footage ADD CONSTRAINT footage_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.inference ADD CONSTRAINT inference_run_id_fkey FOREIGN KEY (run_id) REFERENCES cards.runs(id);

ALTER TABLE ONLY cards.inference ADD CONSTRAINT inference_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.lines ADD CONSTRAINT lines_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.messages ADD CONSTRAINT messages_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.messages ADD CONSTRAINT messages_event_id_fkey FOREIGN KEY (event_id) REFERENCES cards.events(id);

ALTER TABLE ONLY cards.posts ADD CONSTRAINT posts_card_id_version_fkey FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version);

ALTER TABLE ONLY cards.published ADD CONSTRAINT published_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.punches ADD CONSTRAINT punches_card_id_version_fkey FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version);

ALTER TABLE ONLY cards.punches ADD CONSTRAINT punches_carried_from_fkey FOREIGN KEY (carried_from) REFERENCES cards.punches(id);

ALTER TABLE ONLY cards.punches ADD CONSTRAINT punches_run_id_fkey FOREIGN KEY (run_id) REFERENCES cards.runs(id);

ALTER TABLE ONLY cards.punches ADD CONSTRAINT punches_step_fkey FOREIGN KEY (step) REFERENCES cards.steps(step);

ALTER TABLE ONLY cards.questions ADD CONSTRAINT questions_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.results ADD CONSTRAINT results_published_id_fkey FOREIGN KEY (published_id) REFERENCES cards.published(id);

ALTER TABLE ONLY cards.reversals ADD CONSTRAINT reversals_punch_id_fkey FOREIGN KEY (punch_id) REFERENCES cards.punches(id);

ALTER TABLE ONLY cards.role_models ADD CONSTRAINT role_models_role_fkey FOREIGN KEY (role) REFERENCES cards.roles(name);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_agent_check FOREIGN KEY (agent) REFERENCES cards.roles(name);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_brief_id_fkey FOREIGN KEY (brief_id) REFERENCES cards.briefs(id);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_card_id_version_fkey FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_event_id_fkey FOREIGN KEY (event_id) REFERENCES cards.events(id);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.runs ADD CONSTRAINT runs_step_fkey FOREIGN KEY (step) REFERENCES cards.steps(step);

ALTER TABLE ONLY cards.shelf ADD CONSTRAINT shelf_card_id_fkey FOREIGN KEY (card_id) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.shelf ADD CONSTRAINT shelf_returned_card_fkey FOREIGN KEY (returned_card) REFERENCES cards.cards(id);

ALTER TABLE ONLY cards.shelf ADD CONSTRAINT shelf_run_id_fkey FOREIGN KEY (run_id) REFERENCES cards.runs(id);

ALTER TABLE ONLY cards.shelf ADD CONSTRAINT shelf_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

ALTER TABLE ONLY cards.shelf ADD CONSTRAINT shelf_type_fkey FOREIGN KEY (type) REFERENCES cards.video_types(name);

ALTER TABLE ONLY cards.uses ADD CONSTRAINT uses_card_id_version_fkey FOREIGN KEY (card_id, version) REFERENCES cards.card_versions(card_id, version);

ALTER TABLE ONLY cards.uses ADD CONSTRAINT uses_footage_id_fkey FOREIGN KEY (footage_id) REFERENCES cards.footage(id);

ALTER TABLE ONLY cards.uses ADD CONSTRAINT uses_source_id_fkey FOREIGN KEY (source_id) REFERENCES cards.sources(id);

INSERT INTO cards.steps (step, name, actor, proof) VALUES (1, 'Received', 'watcher', 'Source ID and file hash');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (4, 'Checked', 'checks', 'Result of every automatic check');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (6, 'Approved', 'admin', 'Exact version, copy, platforms, post time');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (7, 'Posted', 'publisher', 'Confirmed live URL for each platform');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (2, 'Moment picked', 'producer', 'Start, end, the one point it makes, why it fits the brief, the hook, the video type');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (3, 'Edited', 'editor', 'Clip path, SHA-256, duration, summary of the edit, post copy, footage used');
INSERT INTO cards.steps (step, name, actor, proof) VALUES (5, 'Reviewed', 'critic', 'Pass or would send back, and one clear reason');
INSERT INTO cards.roles (name, ai, renders) VALUES ('producer', true, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('editor', true, true);
INSERT INTO cards.roles (name, ai, renders) VALUES ('checks', false, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('critic', true, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('second_look', true, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('publisher', false, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('strategist', true, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('results', true, false);
INSERT INTO cards.roles (name, ai, renders) VALUES ('labeler', true, false);
INSERT INTO cards.settings (only_row, posting_enabled, auto_approve, critic_may_send_back, daily_runs, shelve_after) VALUES (true, false, false, false, 40, '3 days');
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('live_moment', 'Mindset, a question answered or a conversation: the whole exchange', 'optional', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('then_vs_now', 'The same pose or lift on two real dates', 'subject', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('day_of_eating', 'Each meal of a day in order', 'opens', true, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('talking_head', 'Their face and words lead; footage only where it shows what they mean', 'optional', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('room_talking_head', 'The creator on camera, title and captions, little or no extra footage', 'optional', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('live_lift', 'A full set, with their explanation over it if they gave one', 'optional', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('voiceover', 'A narration they recorded on purpose, with matching footage', 'optional', false, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('meal', 'Physique, the food, their reason', 'opens', true, false);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('diet_talk', 'The creator talking about food or diet', 'opens', true, true);
INSERT INTO cards.video_types (name, about, physique, food, retired) VALUES ('physique_checkin', 'Their physique throughout, with the date', 'subject', false, false);
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (1, 'producer', 'claude-opus-5-6', 'plan', '2026-12-26 01:01:33.449913-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (2, 'editor', 'claude-opus-5-6', 'plan', '2026-12-26 01:01:33.4501-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (3, 'strategist', 'claude-opus-5-6', 'plan', '2026-12-26 01:01:33.450105-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (4, 'critic', 'claude-sonnet-5-6', 'plan', '2026-12-26 01:01:33.450108-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (5, 'second_look', 'claude-sonnet-5-6', 'plan', '2026-12-26 01:01:33.450111-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (6, 'results', 'claude-haiku-5-5', 'build', '2026-12-26 01:01:33.450113-05');
INSERT INTO cards.role_models (id, role, model, set_by, set_at) OVERRIDING SYSTEM VALUE VALUES (7, 'labeler', 'claude-sonnet-5-6', 'plan', '2026-12-26 01:01:33.515352-05');
SELECT pg_catalog.setval('cards.role_models_id_seq', 7, true);
INSERT INTO cards.consumers (name) VALUES ('agents');
INSERT INTO cards.consumers (name) VALUES ('telegram');
