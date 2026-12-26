-- The punch card. Tables hold the facts; the functions below are the only way to change them.
-- Runs as the database superuser inside one transaction. Everything is owned by cards_owner, which cannot log in.

create schema cards authorization cards_owner;
set local role cards_owner;
set local search_path = cards;

-- ---------------------------------------------------------------- legend

create table steps (
  step   int primary key check (step between 1 and 7),
  name   text not null,
  actor  text not null,
  proof  text not null
);
insert into steps values
  (1, 'Received',      'watcher',   'Source ID and file hash'),
  (2, 'Moment picked', 'producer',  'Start, end, the one point it makes, why it fits the brief, post copy'),
  (3, 'Edited',        'editor',    'Clip path, SHA-256, duration, summary of the edit'),
  (4, 'Checked',       'checks',    'Result of every automatic check'),
  (5, 'Reviewed',      'critic',    'Score for each criterion and one clear reason'),
  (6, 'Approved',      'admin',       'Exact version, copy, platforms, post time'),
  (7, 'Posted',        'publisher', 'Confirmed live URL for each platform');

-- Both stay false until the admin changes them. No function changes them in this phase.
create table settings (
  only_row        boolean primary key default true check (only_row),
  posting_enabled boolean not null default false,
  auto_approve    boolean not null default false
);
insert into settings default values;

-- ---------------------------------------------------------------- tables

create table briefs (
  id         bigint generated always as identity primary key,
  goal       text not null check (btrim(goal) <> ''),
  look_for   text not null default '',
  avoid      text not null default '',
  tone       text not null default '',
  must_have  text not null default '',
  created_at timestamptz not null default clock_timestamp()
);

create table sources (
  id              bigint generated always as identity primary key,
  path            text not null,
  content_hash    text not null unique check (content_hash ~ '^[0-9a-f]{64}$'),
  duration_s      numeric not null check (duration_s > 0),
  transcript_path text,
  received_at     timestamptz not null default clock_timestamp()
);

create table cards (
  id              bigint generated always as identity primary key,
  source_id       bigint not null references sources,
  brief_id        bigint not null references briefs,
  label           text not null check (btrim(label) <> ''),
  start_s         numeric not null check (start_s >= 0),
  end_s           numeric not null,
  point           text not null check (btrim(point) <> ''),
  current_version int not null default 1,
  step            int not null references steps,          -- the step that is open now
  status          text not null default 'open' check (status in ('open', 'held', 'stuck', 'dropped', 'posted')),
  stuck_owner     text check (stuck_owner in ('admin', 'producer', 'system')),
  stuck_reason    text,
  redo_limit_hit  boolean not null default false,        -- stuck because the checks and Critic used both redos
  replaces        bigint references cards,
  created_at      timestamptz not null default clock_timestamp(),
  check (end_s > start_s),
  check ((status = 'stuck') = (stuck_owner is not null)),
  check ((status = 'stuck') = (stuck_reason is not null)),
  check (status = 'stuck' or not redo_limit_hit)
);

create table card_versions (
  card_id       bigint not null references cards,
  version       int not null check (version >= 1),
  redo_scope    text check (redo_scope in ('edit', 'copy', 'both')),   -- why this version exists; null for the first
  clip_path     text,
  video_sha256  text check (video_sha256 ~ '^[0-9a-f]{64}$'),
  duration_s    numeric check (duration_s > 0),
  copy          jsonb,
  copy_hash     text,
  proposed_time timestamptz,
  notes         text,
  critic_not_satisfied text,                             -- set when the Producer sends it to the admin past the Critic
  created_at    timestamptz not null default clock_timestamp(),
  primary key (card_id, version),
  unique (card_id, video_sha256, copy_hash)
);

create table runs (
  id          bigint generated always as identity primary key,
  agent       text not null check (agent in ('producer', 'editor', 'checks', 'critic', 'publisher')),
  source_id   bigint not null references sources,
  card_id     bigint,
  version     int,
  brief_id    bigint not null references briefs,
  session_id  text,
  token_hash  text not null unique,
  expires_at  timestamptz not null,
  started_at  timestamptz not null default clock_timestamp(),
  ended_at    timestamptz,
  exit_status text,
  cost_usd    numeric,
  log_path    text,
  foreign key (card_id, version) references card_versions,
  check ((card_id is null) = (version is null)),
  check (agent = 'producer' or card_id is not null)
);

create table punches (
  id           bigint generated always as identity primary key,
  card_id      bigint not null,
  version      int not null,
  step         int not null references steps,
  actor        text not null,
  via          text not null,
  result       text not null check (result in ('pass', 'redo', 'drop', 'stuck', 'hold', 'sent_anyway')),
  scope        text check (scope in ('edit', 'copy', 'both')),
  proof        jsonb not null default '{}',
  reason       text,
  run_id       bigint references runs,
  carried_from bigint references punches,                -- a step carried forward from an earlier version
  created_at   timestamptz not null default clock_timestamp(),
  foreign key (card_id, version) references card_versions
);
create index on punches (card_id, version, step);

create table reversals (
  id         bigint generated always as identity primary key,
  punch_id   bigint not null unique references punches,
  actor      text not null,
  via        text not null,
  reason     text,
  created_at timestamptz not null default clock_timestamp()
);

create table events (
  id         bigint generated always as identity primary key,
  type       text not null check (type in (
    'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested',
    'redo.limit_reached', 'clip.ready', 'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone',
    'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved',
    'copy.revised', 'card.stuck')),                      -- these two are additions to the brief
  source_id  bigint references sources,
  card_id    bigint,
  version    int,
  payload    jsonb not null default '{}',
  created_at timestamptz not null default clock_timestamp(),
  foreign key (card_id, version) references card_versions
);

create table deliveries (
  event_id         bigint not null references events,
  consumer         text not null,
  state            text not null default 'pending' check (state in ('pending', 'leased', 'done', 'failed')),
  attempts         int not null default 0,
  lease_expires_at timestamptz,
  last_error       text,
  primary key (event_id, consumer)
);

create table questions (
  id          bigint generated always as identity primary key,
  card_id     bigint not null references cards,
  question    text not null check (btrim(question) <> ''),
  at_s        numeric,
  asked_by    text not null,
  asked_at    timestamptz not null default clock_timestamp(),
  answer      text,
  answered_by text,
  answered_at timestamptz
);

create table posts (
  card_id        bigint not null,
  platform       text not null check (platform in ('tiktok', 'youtube')),
  version        int not null,
  state          text not null check (state in ('sending', 'unclear', 'scheduled', 'live', 'failed')),
  copy           jsonb not null,
  scheduled_time timestamptz not null,
  external_id    text,
  live_url       text,
  share_state    text,
  last_response  text,
  updated_at     timestamptz not null default clock_timestamp(),
  primary key (card_id, platform),                       -- the rule that prevents a second post
  foreign key (card_id, version) references card_versions,
  check (state <> 'live' or live_url ~ '^https://')
);

-- ---------------------------------------------------------------- history cannot be rewritten

create function forbid_change() returns trigger language plpgsql as $$
begin
  raise exception '% is append-only', tg_table_name using errcode = 'P0001', detail = 'append_only';
end $$;

do $$
declare t text;
begin
  foreach t in array array['punches', 'reversals', 'events', 'briefs'] loop
    execute format('create trigger append_only before update or delete on cards.%I
                    for each row execute function cards.forbid_change()', t);
    execute format('create trigger no_truncate before truncate on cards.%I
                    for each statement execute function cards.forbid_change()', t);
  end loop;
end $$;

-- ---------------------------------------------------------------- internal helpers (no role may call these)

-- Every refusal carries a stable code in DETAIL and a plain sentence in the message.
create function refuse(p_code text, p_message text) returns void language plpgsql as $$
begin
  raise exception '%', p_message using errcode = 'P0001', detail = p_code;
end $$;

create function emit(p_type text, p_source bigint, p_card bigint, p_version int, p_payload jsonb default '{}')
returns bigint language plpgsql as $$
declare v_id bigint;
begin
  insert into events (type, source_id, card_id, version, payload)
  values (p_type, p_source, p_card, p_version, coalesce(p_payload, '{}')) returning id into v_id;
  perform pg_notify('cards', v_id::text);
  return v_id;
end $$;

-- Who is a person's session? Decided by the database login, never by the caller.
create function owner_via() returns text language plpgsql stable as $$
begin
  if session_user = 'cards_admin' then return 'cli'; end if;
  if session_user = 'cards_telegram' then return 'telegram'; end if;
  perform refuse('not_admin', 'Only the admin can do this');
end $$;

create function run_for(p_token text) returns runs language plpgsql as $$
declare r runs;
begin
  select * into r from runs
   where token_hash = encode(sha256(convert_to(coalesce(p_token, ''), 'UTF8')), 'hex') for share;
  if not found then perform refuse('bad_token', 'This run token is not known'); end if;
  if r.ended_at is not null then perform refuse('token_used', 'This run has ended, so its token no longer works'); end if;
  if r.expires_at <= clock_timestamp() then perform refuse('token_expired', 'This run token has expired'); end if;
  return r;
end $$;

create function lock_card(p_card bigint) returns cards language plpgsql as $$
declare c cards;
begin
  select * into c from cards where id = p_card for update;
  if not found then perform refuse('no_such_card', format('There is no card #%s', p_card)); end if;
  return c;
end $$;

-- A producer's token covers one source and its cards. Every other token covers one card and version.
create function check_cover(r runs, c cards, p_version int) returns void language plpgsql as $$
begin
  if r.agent = 'producer' then
    if c.source_id <> r.source_id then
      perform refuse('out_of_scope', format('This token covers source %s, and card #%s is from another', r.source_id, c.id));
    end if;
  elsif c.id <> r.card_id or p_version is distinct from r.version then
    perform refuse('out_of_scope', format('This token covers only card #%s v%s', r.card_id, r.version));
  end if;
end $$;

create function is_passed(p_card bigint, p_version int, p_step int) returns boolean language sql stable as $$
  select exists (select 1 from cards.punches p
    where p.card_id = p_card and p.version = p_version and p.step = p_step and p.result in ('pass', 'sent_anyway')
      and not exists (select 1 from cards.reversals v where v.punch_id = p.id))
$$;

create function carry(p_card bigint, p_from int, p_to int, p_step int) returns void language sql as $$
  insert into cards.punches (card_id, version, step, actor, via, result, proof, reason, run_id, carried_from)
  select p.card_id, p_to, p.step, p.actor, p.via, p.result, p.proof, p.reason, p.run_id, p.id
    from cards.punches p
   where p.card_id = p_card and p.version = p_from and p.step = p_step and p.result = 'pass'
   order by p.id desc limit 1
$$;

create function need_text(p_value text, p_name text) returns void language plpgsql as $$
begin
  if btrim(coalesce(p_value, '')) = '' then
    perform refuse('bad_proof', format('"%s" is missing', p_name));
  end if;
end $$;

create function need_number(p_proof jsonb, p_key text) returns numeric language plpgsql as $$
begin
  if jsonb_typeof(p_proof -> p_key) is distinct from 'number' then
    perform refuse('bad_proof', format('"%s" must be a number', p_key));
  end if;
  return (p_proof ->> p_key)::numeric;
end $$;

-- Copy is {"tiktok": {"title", "caption", "hashtags": []}, "youtube": {...}}. Hashtag rules are an automatic check.
create function check_copy(p_copy jsonb) returns text language plpgsql as $$
declare k text; v jsonb;
begin
  if jsonb_typeof(p_copy) is distinct from 'object' or p_copy = '{}' then
    perform refuse('bad_proof', '"copy" must have an entry for at least one platform');
  end if;
  for k, v in select * from jsonb_each(p_copy) loop
    if k not in ('tiktok', 'youtube') then perform refuse('bad_proof', format('Unknown platform "%s" in copy', k)); end if;
    if jsonb_typeof(v) <> 'object' then perform refuse('bad_proof', format('Copy for %s must be an object', k)); end if;
    if jsonb_typeof(v -> 'title') is distinct from 'string' or btrim(v ->> 'title') = ''
       or jsonb_typeof(v -> 'caption') is distinct from 'string' or btrim(v ->> 'caption') = ''
       or jsonb_typeof(v -> 'hashtags') is distinct from 'array' then
      perform refuse('bad_proof', format('Copy for %s needs a title, a caption and a list of hashtags', k));
    end if;
  end loop;
  return encode(sha256(convert_to(p_copy::text, 'UTF8')), 'hex');
end $$;

create function check_not_repeat(p_card bigint, p_version int, p_sha text, p_copy_hash text) returns void
language plpgsql as $$
declare v int;
begin
  select version into v from card_versions
   where card_id = p_card and version <> p_version and video_sha256 = p_sha and copy_hash = p_copy_hash limit 1;
  if found then
    perform refuse('unchanged', format('The video and copy are both the same as v%s of this card', v));
  end if;
end $$;

create function set_stuck(c cards, p_step int, p_actor text, p_via text, p_run bigint, p_owner text, p_reason text,
                          p_proof jsonb, p_limit boolean default false) returns bigint language plpgsql as $$
declare v_id bigint;
begin
  perform need_text(p_reason, 'reason');
  if p_owner is null or p_owner not in ('admin', 'producer', 'system') then
    perform refuse('bad_proof', 'Stuck needs an "owner": admin, producer or system');
  end if;
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, p_step, p_actor, p_via, 'stuck',
          coalesce(p_proof, '{}') || jsonb_build_object('owner', p_owner), p_reason, p_run) returning id into v_id;
  update cards set status = 'stuck', stuck_owner = p_owner, stuck_reason = p_reason, redo_limit_hit = p_limit
   where id = c.id;
  perform emit(case when p_limit then 'redo.limit_reached' when p_owner = 'admin' then 'needs.admin' else 'card.stuck' end,
               c.source_id, c.id, c.current_version,
               jsonb_build_object('owner', p_owner, 'reason', p_reason, 'step', p_step));
  return v_id;
end $$;

create function set_dropped(c cards, p_actor text, p_via text, p_run bigint, p_reason text) returns bigint
language plpgsql as $$
declare v_id bigint;
begin
  perform need_text(p_reason, 'reason');
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, c.step, p_actor, p_via, 'drop',
          jsonb_build_object('before', jsonb_build_object('status', c.status, 'stuck_owner', c.stuck_owner,
            'stuck_reason', c.stuck_reason, 'redo_limit_hit', c.redo_limit_hit)), p_reason, p_run) returning id into v_id;
  update cards set status = 'dropped', stuck_owner = null, stuck_reason = null, redo_limit_hit = false where id = c.id;
  perform emit('clip.dropped', c.source_id, c.id, c.current_version,
               jsonb_build_object('reason', p_reason, 'by', p_actor));
  return v_id;
end $$;

-- Closes this version and opens the next one at the step its scope calls for.
create function open_redo(c cards, p_actor text, p_via text, p_run bigint, p_scope text, p_proof jsonb, p_reason text)
returns jsonb language plpgsql as $$
declare
  old card_versions;
  v_new int := c.current_version + 1;
  v_step int;
  v_punch bigint;
  v_used int;
begin
  perform need_text(p_reason, 'reason');
  if p_scope is null or p_scope not in ('edit', 'copy', 'both') then
    perform refuse('bad_scope', 'A redo needs a scope: edit, copy or both');
  end if;

  if p_actor in ('checks', 'critic') then
    select count(*) into v_used from punches
     where card_id = c.id and result = 'redo' and actor in ('checks', 'critic');
    if v_used >= 2 then
      v_punch := set_stuck(c, c.step, p_actor, p_via, p_run, 'producer', p_reason,
                           coalesce(p_proof, '{}') || jsonb_build_object('wanted_scope', p_scope), true);
      return jsonb_build_object('result', 'redo_limit_reached', 'punch', v_punch, 'card', c.id,
                                'version', c.current_version, 'step', c.step);
    end if;
  end if;

  insert into punches (card_id, version, step, actor, via, result, scope, proof, reason, run_id)
  values (c.id, c.current_version, c.step, p_actor, p_via, 'redo', p_scope, coalesce(p_proof, '{}'), p_reason, p_run)
  returning id into v_punch;

  select * into old from card_versions where card_id = c.id and version = c.current_version;
  insert into card_versions (card_id, version, redo_scope, clip_path, video_sha256, duration_s, copy, copy_hash,
                             proposed_time, notes)
  values (c.id, v_new, p_scope,
          case when p_scope = 'copy' then old.clip_path end,
          case when p_scope = 'copy' then old.video_sha256 end,
          case when p_scope = 'copy' then old.duration_s end,
          case when p_scope = 'edit' then old.copy end,
          case when p_scope = 'edit' then old.copy_hash end,
          old.proposed_time,
          case when p_scope = 'copy' then old.notes end);
  perform carry(c.id, c.current_version, v_new, 1);
  if p_scope = 'edit' then
    perform carry(c.id, c.current_version, v_new, 2);
    v_step := 3;
  else
    v_step := 2;  -- the copy is part of step 2's proof, so the Producer punches step 2 again with the new copy
  end if;
  update cards set current_version = v_new, step = v_step, status = 'open' where id = c.id;
  perform emit('redo.requested', c.source_id, c.id, v_new,
               jsonb_build_object('scope', p_scope, 'reason', p_reason, 'by', p_actor, 'from_version', c.current_version));
  return jsonb_build_object('result', 'redo', 'punch', v_punch, 'card', c.id, 'version', v_new, 'step', v_step);
end $$;

-- Proof of each step. Returns the proof to store, or refuses.
create function check_proof(c cards, p_step int, p_result text, p_proof jsonb) returns jsonb language plpgsql as $$
declare
  ver card_versions;
  v_name text;
  v_item jsonb;
  v_failed int := 0;
  v_total numeric := 0;
  v_low numeric := 5;
  v_score numeric;
begin
  select * into ver from card_versions where card_id = c.id and version = c.current_version;

  if p_step = 3 then
    perform need_text(p_proof ->> 'clip_path', 'clip_path');
    perform need_text(p_proof ->> 'summary', 'summary');
    if need_number(p_proof, 'duration_s') <= 0 then perform refuse('bad_proof', '"duration_s" must be above 0'); end if;
    if coalesce(p_proof ->> 'video_sha256', '') !~ '^[0-9a-f]{64}$' then
      perform refuse('bad_proof', '"video_sha256" must be a SHA-256');
    end if;

  elsif p_step = 4 then
    if p_proof ->> 'video_sha256' is distinct from ver.video_sha256 then
      perform refuse('bad_proof', 'The checked file is not the file the Editor submitted');
    end if;
    foreach v_name in array array['opens', 'format', 'audio_present', 'lengths_match', 'motion', 'last_word',
                                  'hash', 'captions', 'copy_rules'] loop
      v_item := p_proof -> 'checks' -> v_name;
      if jsonb_typeof(v_item -> 'ok') is distinct from 'boolean' then
        perform refuse('bad_proof', format('The result of the "%s" check is missing', v_name));
      end if;
      if not (v_item ->> 'ok')::boolean then v_failed := v_failed + 1; end if;
    end loop;
    if jsonb_typeof(p_proof -> 'flagged_words') is distinct from 'array' then
      perform refuse('bad_proof', '"flagged_words" must be a list (empty if there are none)');
    end if;
    if p_result = 'pass' and v_failed > 0 then perform refuse('bad_proof', 'A clip with a failed check cannot pass'); end if;
    if p_result = 'redo' and v_failed = 0 then perform refuse('bad_proof', 'Every check passed, so there is nothing to redo'); end if;

  elsif p_step = 5 then
    foreach v_name in array array['opens_strong', 'one_point', 'fits_brief', 'captions', 'ends_cleanly', 'copy_matches'] loop
      if jsonb_typeof(p_proof -> 'scores') is distinct from 'object' then
        perform refuse('bad_proof', '"scores" is missing');
      end if;
      v_score := need_number(p_proof -> 'scores', v_name);
      if v_score not in (1, 2, 3, 4, 5) then perform refuse('bad_proof', format('"%s" must be 1 to 5', v_name)); end if;
      v_total := v_total + v_score;
      v_low := least(v_low, v_score);
    end loop;
    if p_result = 'pass' and (v_low < 3 or v_total / 6 < 4) then
      perform refuse('bad_proof', 'A pass needs every score at least 3 and an average of at least 4');
    end if;
  end if;
  return p_proof;
end $$;

-- The core. The caller has already locked the card and worked out who is acting.
create function do_punch(c cards, p_version int, p_step int, p_actor text, p_via text, p_run bigint,
                         p_result text, p_scope text, p_proof jsonb, p_reason text) returns jsonb language plpgsql as $$
declare
  ver card_versions;
  v_owner text;
  v_proof jsonb := coalesce(p_proof, '{}');
  v_hash text;
  v_time timestamptz;
  v_id bigint;
  v_next int;
begin
  if jsonb_typeof(v_proof) <> 'object' then perform refuse('bad_proof', 'Proof must be a JSON object'); end if;
  if c.status in ('dropped', 'posted') then
    perform refuse('card_closed', format('Card #%s is closed (%s)', c.id, c.status));
  end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if c.status = 'stuck' then
    perform refuse('card_stuck', format('Card #%s is stuck: %s', c.id, c.stuck_reason));
  end if;
  select actor into v_owner from steps where step = p_step;
  if not found then perform refuse('no_such_step', 'Steps run from 1 to 7'); end if;
  if v_owner <> p_actor then
    perform refuse('wrong_actor', format('Step %s belongs to %s, not %s', p_step, v_owner, p_actor));
  end if;
  if is_passed(c.id, c.current_version, p_step) then
    perform refuse('step_closed', format('Step %s of card #%s v%s is already closed', p_step, c.id, c.current_version));
  end if;
  if p_step <> c.step or (p_step > 1 and not is_passed(c.id, c.current_version, p_step - 1)) then
    perform refuse('step_skipped', format('Step %s is not open. Card #%s v%s is at step %s',
                                          p_step, c.id, c.current_version, c.step));
  end if;
  if p_result is null or p_result not in ('pass', 'redo', 'stuck', 'hold')
     or (p_result = 'redo' and p_step not in (4, 5, 6)) or (p_result = 'hold' and p_step <> 6) then
    perform refuse('bad_result', format('"%s" is not allowed at step %s', p_result, p_step));
  end if;
  if p_result <> 'redo' and p_scope is not null then
    perform refuse('bad_scope', 'Only a redo has a scope');
  end if;

  if p_result = 'stuck' then
    v_id := set_stuck(c, p_step, p_actor, p_via, p_run, v_proof ->> 'owner', p_reason, v_proof);
    return jsonb_build_object('result', 'stuck', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', p_step);
  end if;

  if p_result = 'redo' then
    if p_step < 6 then v_proof := check_proof(c, p_step, 'redo', v_proof); end if;
    return open_redo(c, p_actor, p_via, p_run, p_scope, v_proof, p_reason);
  end if;

  if p_result = 'hold' then
    if c.status = 'held' then perform refuse('already_held', format('Card #%s is already on hold', c.id)); end if;
    insert into punches (card_id, version, step, actor, via, result, reason, run_id)
    values (c.id, c.current_version, p_step, p_actor, p_via, 'hold', p_reason, p_run) returning id into v_id;
    update cards set status = 'held' where id = c.id;
    perform emit('clip.held', c.source_id, c.id, c.current_version, jsonb_build_object('reason', p_reason));
    return jsonb_build_object('result', 'hold', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', p_step);
  end if;

  -- pass
  select * into ver from card_versions where card_id = c.id and version = c.current_version;
  if p_step = 2 then                                     -- new copy after a copy or both redo
    v_hash := check_copy(v_proof -> 'copy');
    if ver.redo_scope = 'copy' then
      perform check_not_repeat(c.id, c.current_version, ver.video_sha256, v_hash);
    end if;
    begin
      v_time := coalesce((v_proof ->> 'proposed_time')::timestamptz, ver.proposed_time);
    exception when invalid_datetime_format or datetime_field_overflow then
      perform refuse('bad_proof', '"proposed_time" is not a time');
    end;
    v_proof := v_proof || jsonb_build_object('start_s', c.start_s, 'end_s', c.end_s, 'point', c.point);
    update card_versions set copy = v_proof -> 'copy', copy_hash = v_hash, proposed_time = v_time
     where card_id = c.id and version = c.current_version;
  elsif p_step = 3 then
    v_proof := check_proof(c, 3, 'pass', v_proof);
    perform check_not_repeat(c.id, c.current_version, v_proof ->> 'video_sha256', ver.copy_hash);
    update card_versions set clip_path = v_proof ->> 'clip_path', video_sha256 = v_proof ->> 'video_sha256',
           duration_s = (v_proof ->> 'duration_s')::numeric, notes = v_proof ->> 'summary'
     where card_id = c.id and version = c.current_version;
  elsif p_step in (4, 5) then
    v_proof := check_proof(c, p_step, 'pass', v_proof);
    if p_step = 5 then perform need_text(p_reason, 'reason'); end if;
  elsif p_step = 6 then
    begin
      v_time := coalesce((v_proof ->> 'post_time')::timestamptz, ver.proposed_time);
    exception when invalid_datetime_format or datetime_field_overflow then
      perform refuse('bad_proof', '"post_time" is not a time');
    end;
    if v_time is null then perform refuse('bad_proof', 'Choose a post time: none was proposed'); end if;
    if v_time < clock_timestamp() - interval '5 minutes' then
      perform refuse('time_passed', 'That post time has passed. Choose a new one');
    end if;
    if not v_proof ? 'platforms' then
      v_proof := v_proof || jsonb_build_object('platforms', (select jsonb_agg(k order by k) from jsonb_object_keys(ver.copy) k));
    end if;
    if jsonb_typeof(v_proof -> 'platforms') <> 'array' or jsonb_array_length(v_proof -> 'platforms') = 0
       or exists (select 1 from jsonb_array_elements_text(v_proof -> 'platforms') p where not ver.copy ? p) then
      perform refuse('bad_proof', 'Choose platforms that this version has copy for');
    end if;
    -- The database writes down exactly what was approved.
    v_proof := jsonb_build_object('version', c.current_version, 'video_sha256', ver.video_sha256, 'clip_path', ver.clip_path,
      'copy', ver.copy, 'copy_hash', ver.copy_hash, 'platforms', v_proof -> 'platforms', 'post_time', v_time);
  elsif p_step = 7 then
    select jsonb_build_object('urls', jsonb_object_agg(a.platform, p.live_url)) into v_proof
      from (select distinct jsonb_array_elements_text(x.proof -> 'platforms') platform
              from punches x where x.id = (select max(id) from punches where card_id = c.id
                and version = c.current_version and step = 6 and result = 'pass')) a
      left join posts p on p.card_id = c.id and p.platform = a.platform and p.version = c.current_version and p.state = 'live';
    if exists (select 1 from jsonb_each(v_proof -> 'urls') u where u.value = 'null') then
      perform refuse('bad_proof', 'Not every approved platform is confirmed live with a URL');
    end if;
  else
    perform refuse('bad_result', 'Step 1 is copied from the source when a card is created');
  end if;

  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, p_step, p_actor, p_via, 'pass', v_proof, p_reason, p_run) returning id into v_id;

  v_next := p_step + 1;
  if p_step = 2 and ver.redo_scope = 'copy' then
    perform carry(c.id, c.current_version - 1, c.current_version, 3);
    v_next := 4;
  end if;
  update cards set step = least(v_next, 7), status = case when p_step = 7 then 'posted' else 'open' end where id = c.id;

  if p_step = 2 then
    perform emit('copy.revised', c.source_id, c.id, c.current_version, jsonb_build_object('next_step', v_next));
  else
    perform emit((array['clip.edited', 'clip.checked', 'clip.reviewed', 'clip.approved', 'clip.posted'])[p_step - 2],
                 c.source_id, c.id, c.current_version, jsonb_build_object('punch', v_id));
    if p_step = 5 then perform emit('clip.ready', c.source_id, c.id, c.current_version, '{}'); end if;
  end if;
  return jsonb_build_object('result', 'pass', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', p_step);
end $$;

-- ---------------------------------------------------------------- for agents: everything takes a run token

create function punch(p_token text, p_card bigint, p_version int, p_step int, p_result text,
                      p_scope text default null, p_proof jsonb default '{}', p_reason text default null)
returns jsonb language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if p_result = 'drop' then
    perform refuse('bad_result', 'Only the admin drops a card directly. The Producer drops one that is waiting for its decision');
  end if;
  return do_punch(c, p_version, p_step, r.agent, 'run', r.id, p_result, p_scope, p_proof, p_reason);
end $$;

-- Creates a card: copies the source's Received record into step 1 and punches step 2, together.
-- With p_replaces it also drops the card this one takes over from.
create function pick_moment(p_token text, p_label text, p_start numeric, p_end numeric, p_point text, p_why text,
                            p_copy jsonb, p_proposed_time timestamptz default null, p_replaces bigint default null)
returns jsonb language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; s sources; old cards; v_card bigint; v_hash text; v_id bigint;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer picks moments'); end if;
  select * into s from sources where id = r.source_id;
  if p_start is null or p_end is null or p_start < 0 or p_end <= p_start or p_end > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_label, 'label');
  perform need_text(p_point, 'point');
  perform need_text(p_why, 'why it fits the brief');
  v_hash := check_copy(p_copy);
  if p_replaces is not null then
    old := lock_card(p_replaces);
    perform check_cover(r, old, old.current_version);
    if old.status <> 'stuck' or old.stuck_owner <> 'producer' then
      perform refuse('not_waiting', format('Card #%s is not waiting for the Producer', old.id));
    end if;
  end if;

  insert into cards (source_id, brief_id, label, start_s, end_s, point, step, replaces)
  values (s.id, r.brief_id, p_label, p_start, p_end, p_point, 3, p_replaces) returning id into v_card;
  insert into card_versions (card_id, version, copy, copy_hash, proposed_time)
  values (v_card, 1, p_copy, v_hash, p_proposed_time);
  insert into punches (card_id, version, step, actor, via, result, proof, created_at)
  values (v_card, 1, 1, 'watcher', 'source', 'pass',
          jsonb_build_object('source_id', s.id, 'content_hash', s.content_hash), s.received_at);
  insert into punches (card_id, version, step, actor, via, result, proof, run_id)
  values (v_card, 1, 2, 'producer', 'run', 'pass',
          jsonb_build_object('start_s', p_start, 'end_s', p_end, 'point', p_point, 'why', p_why, 'copy', p_copy), r.id)
  returning id into v_id;
  if p_replaces is not null then
    perform set_dropped(old, 'producer', 'run', r.id, format('Replaced by card #%s', v_card));
  end if;
  perform emit('card.created', s.id, v_card, 1, jsonb_build_object('replaces', p_replaces));
  return jsonb_build_object('result', 'pass', 'punch', v_id, 'card', v_card, 'version', 1, 'step', 2);
end $$;

-- What the Producer may do with a card that is waiting for it. (To pick a different moment, see pick_moment.)
create function producer_decide(p_token text, p_card bigint, p_choice text, p_reason text)
returns jsonb language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; v_id bigint;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer makes this decision'); end if;
  perform check_cover(r, c, c.current_version);
  if c.status <> 'stuck' or c.stuck_owner <> 'producer' then
    perform refuse('not_waiting', format('Card #%s is not waiting for the Producer', c.id));
  end if;
  perform need_text(p_reason, 'reason');

  if p_choice = 'drop' then
    v_id := set_dropped(c, 'producer', 'run', r.id, p_reason);
  elsif p_choice = 'send' then
    if not c.redo_limit_hit then
      perform refuse('not_waiting', 'Only a card that used up its redos can be sent past the Critic');
    end if;
    if c.step <> 5 or not is_passed(c.id, c.current_version, 4) then
      perform refuse('checks_failed', 'This version failed the automatic checks, so it cannot be sent to the admin');
    end if;
    insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
    values (c.id, c.current_version, 5, 'producer', 'run', 'sent_anyway',
            jsonb_build_object('critic_reason', c.stuck_reason), p_reason, r.id) returning id into v_id;
    update card_versions set critic_not_satisfied = c.stuck_reason where card_id = c.id and version = c.current_version;
    update cards set status = 'open', step = 6, stuck_owner = null, stuck_reason = null, redo_limit_hit = false where id = c.id;
    perform emit('clip.ready', c.source_id, c.id, c.current_version, jsonb_build_object('critic_not_satisfied', c.stuck_reason));
  elsif p_choice = 'resolve' then
    if c.redo_limit_hit then
      perform refuse('bad_result', 'This card used up its redos: drop it, replace it or send it to the admin');
    end if;
    update cards set status = 'open', stuck_owner = null, stuck_reason = null where id = c.id;
    perform emit('card.resolved', c.source_id, c.id, c.current_version,
                 jsonb_build_object('step', c.step, 'by', 'producer', 'note', p_reason));
  else
    perform refuse('bad_result', 'Choose drop, send or resolve');
  end if;
  return jsonb_build_object('result', p_choice, 'punch', v_id, 'card', c.id, 'version', c.current_version);
end $$;

-- An agent asks the admin something. The card waits; the step stays open.
create function ask(p_token text, p_card bigint, p_version int, p_question text, p_at_s numeric default null)
returns jsonb language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; v_q bigint; v_actor text;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if c.status in ('dropped', 'posted') then perform refuse('card_closed', format('Card #%s is closed', c.id)); end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if c.status = 'stuck' then perform refuse('card_stuck', format('Card #%s is already stuck: %s', c.id, c.stuck_reason)); end if;
  select actor into v_actor from steps where step = c.step;
  if r.agent <> 'producer' and r.agent <> v_actor then
    perform refuse('wrong_actor', format('Card #%s is waiting for %s, not %s', c.id, v_actor, r.agent));
  end if;
  perform need_text(p_question, 'question');
  insert into questions (card_id, question, at_s, asked_by) values (c.id, p_question, p_at_s, r.agent) returning id into v_q;
  perform set_stuck(c, c.step, r.agent, 'run', r.id, 'admin', p_question, jsonb_build_object('question_id', v_q));
  return jsonb_build_object('result', 'stuck', 'question', v_q, 'card', c.id, 'version', c.current_version);
end $$;

-- What a run is allowed to see. The Critic never gets the Editor's notes or earlier verdicts.
create function my_job(p_token text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; v jsonb;
begin
  r := run_for(p_token);
  select jsonb_build_object('agent', r.agent, 'brief', to_jsonb(b) - 'created_at',
           'source', case when r.agent <> 'critic' then to_jsonb(s) end,
           'cards', (select coalesce(jsonb_agg(
              case when r.agent = 'critic' then
                jsonb_build_object('card', c.id, 'version', cv.version, 'clip_path', cv.clip_path, 'copy', cv.copy)
              else
                to_jsonb(c) || jsonb_build_object('version', to_jsonb(cv), 'last_redo', (
                  select jsonb_build_object('by', p.actor, 'scope', p.scope, 'reason', p.reason) from punches p
                   where p.card_id = c.id and p.result = 'redo' order by p.id desc limit 1),
                  'answers', (select jsonb_agg(jsonb_build_object('question', q.question, 'answer', q.answer) order by q.id)
                    from questions q where q.card_id = c.id and q.answer is not null))
              end order by c.id), '[]')
             from cards c join card_versions cv on cv.card_id = c.id
              and cv.version = case when r.agent = 'producer' then c.current_version else r.version end
            where c.source_id = r.source_id and (r.agent = 'producer' or c.id = r.card_id)))
    into v from briefs b, sources s where b.id = r.brief_id and s.id = r.source_id;
  return v;
end $$;

-- ---------------------------------------------------------------- for the Publisher

-- Writes the "sending" row. From here on the admin can no longer undo.
create function post_begin(p_token text, p_card bigint, p_version int, p_platform text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; a jsonb;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher sends posts'); end if;
  if not (select posting_enabled from settings) then perform refuse('posting_off', 'Posting is turned off'); end if;
  if p_version is distinct from c.current_version then perform refuse('old_version', 'This is not the current version'); end if;
  if c.status <> 'open' or c.step <> 7 or not is_passed(c.id, c.current_version, 6) then
    perform refuse('not_approved', format('Card #%s v%s is not approved', c.id, c.current_version));
  end if;
  select proof into a from punches where card_id = c.id and version = c.current_version and step = 6 and result = 'pass'
   order by id desc limit 1;
  if not a -> 'platforms' ? p_platform then perform refuse('not_approved', format('%s was not approved', p_platform)); end if;
  if exists (select 1 from posts where card_id = c.id and platform = p_platform) then
    perform refuse('already_sent', format('Card #%s already has a %s post', c.id, p_platform));
  end if;
  insert into posts (card_id, platform, version, state, copy, scheduled_time)
  values (c.id, p_platform, c.current_version, 'sending', a -> 'copy' -> p_platform, (a ->> 'post_time')::timestamptz);
  return a || jsonb_build_object('platform', p_platform);
end $$;

create function post_update(p_token text, p_card bigint, p_version int, p_platform text, p_state text,
                            p_external_id text default null, p_live_url text default null,
                            p_share_state text default null, p_response text default null) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; v posts;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher updates posts'); end if;
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found then perform refuse('not_sent', 'There is no such post'); end if;
  if p_state is null or p_state not in ('unclear', 'scheduled', 'live', 'failed') then
    perform refuse('bad_result', 'A post becomes unclear, scheduled, live or failed');
  end if;
  if v.state = 'live' and p_state <> 'live' then perform refuse('already_sent', 'This post is already live'); end if;
  if p_state = 'live' and coalesce(p_live_url, v.live_url, '') !~ '^https://' then
    perform refuse('bad_proof', 'A live post needs its URL');
  end if;
  update posts set state = p_state, external_id = coalesce(p_external_id, external_id),
         live_url = coalesce(p_live_url, live_url), share_state = coalesce(p_share_state, share_state),
         last_response = coalesce(p_response, last_response), updated_at = clock_timestamp()
   where card_id = c.id and platform = p_platform;
end $$;

-- ---------------------------------------------------------------- for the listener

create function add_source(p_path text, p_hash text, p_duration numeric, p_transcript text default null) returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_id bigint;
begin
  insert into sources (path, content_hash, duration_s, transcript_path) values (p_path, p_hash, p_duration, p_transcript)
  on conflict (content_hash) do nothing returning id into v_id;
  if v_id is null then
    select id into v_id from sources where content_hash = p_hash;
    perform refuse('source_exists', format('This video is already source %s', v_id));
  end if;
  perform emit('source.received', v_id, null, null, jsonb_build_object('content_hash', p_hash));
  return v_id;
end $$;

create function start_run(p_agent text, p_source bigint, p_card bigint default null, p_version int default null,
                          p_seconds int default 1800) returns table (run_id bigint, token text)
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v_brief bigint; v_source bigint := p_source; v_token text;
begin
  if p_agent = 'producer' then
    if p_card is not null then perform refuse('bad_run', 'A Producer run covers a source, not a card'); end if;
    select max(id) into v_brief from briefs;
    if v_brief is null then perform refuse('no_brief', 'Save a brief first'); end if;
  else
    c := lock_card(p_card);
    if p_version is distinct from c.current_version then
      perform refuse('old_version', format('Card #%s is on v%s', c.id, c.current_version));
    end if;
    v_brief := c.brief_id;
    v_source := c.source_id;
  end if;
  v_token := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
  insert into runs (agent, source_id, card_id, version, brief_id, token_hash, expires_at)
  values (p_agent, v_source, p_card, p_version, v_brief, encode(sha256(convert_to(v_token, 'UTF8')), 'hex'),
          clock_timestamp() + make_interval(secs => p_seconds)) returning id into run_id;
  token := v_token;
  return next;
end $$;

create function end_run(p_run bigint, p_status text, p_session text default null, p_cost numeric default null,
                        p_log text default null) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  update runs set ended_at = clock_timestamp(), exit_status = p_status, session_id = p_session, cost_usd = p_cost,
         log_path = p_log where id = p_run and ended_at is null;
  if not found then perform refuse('bad_run', 'That run is not active'); end if;
end $$;

-- ---------------------------------------------------------------- for the admin (terminal and Telegram)

create function save_brief(p_goal text, p_look_for text default '', p_avoid text default '', p_tone text default '',
                           p_must_have text default '') returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_id bigint;
begin
  perform owner_via();
  perform need_text(p_goal, 'Goal');
  insert into briefs (goal, look_for, avoid, tone, must_have)
  values (p_goal, coalesce(p_look_for, ''), coalesce(p_avoid, ''), coalesce(p_tone, ''), coalesce(p_must_have, ''))
  returning id into v_id;
  perform emit('brief.saved', null, null, null, jsonb_build_object('brief', v_id));
  return v_id;
end $$;

create function decide(p_card bigint, p_version int, p_result text, p_scope text default null,
                       p_proof jsonb default '{}', p_reason text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v_via text; v_id bigint;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if p_result is distinct from 'drop' then
    if p_result = 'stuck' then perform refuse('bad_result', 'Use hold to keep a clip waiting'); end if;
    return do_punch(c, p_version, 6, 'admin', v_via, null, p_result, p_scope, p_proof, p_reason);
  end if;
  -- The admin can drop a card at any step, including one that is stuck.
  if c.status in ('dropped', 'posted') then perform refuse('card_closed', format('Card #%s is closed (%s)', c.id, c.status)); end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card');
  end if;
  v_id := set_dropped(c, 'admin', v_via, null, p_reason);
  return jsonb_build_object('result', 'drop', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', c.step);
end $$;

-- Undoes the approval, hold or drop that is in force now, until the Publisher starts sending.
create function undo(p_card bigint, p_reason text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v_via text; p punches; v_kind text; b jsonb;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card, so it cannot be undone');
  end if;
  v_kind := case when c.status = 'dropped' then 'drop' when c.status = 'held' then 'hold'
                 when c.step = 7 then 'pass' end;
  if v_kind is null then perform refuse('nothing_to_undo', format('Card #%s has no decision to undo', c.id)); end if;
  select * into p from punches x where x.card_id = c.id and x.version = c.current_version and x.result = v_kind
     and (v_kind = 'drop' or x.step = 6) and not exists (select 1 from reversals v where v.punch_id = x.id)
   order by x.id desc limit 1;
  insert into reversals (punch_id, actor, via, reason) values (p.id, 'admin', v_via, p_reason);
  b := case when v_kind = 'drop' then p.proof -> 'before' else '{"status": "open"}' end;
  update cards set step = p.step, status = b ->> 'status', stuck_owner = b ->> 'stuck_owner',
         stuck_reason = b ->> 'stuck_reason', redo_limit_hit = coalesce((b ->> 'redo_limit_hit')::boolean, false)
   where id = c.id;
  perform emit('decision.undone', c.source_id, c.id, c.current_version,
               jsonb_build_object('undone', v_kind, 'punch', p.id, 'step', p.step, 'reason', p_reason));
  return jsonb_build_object('result', 'undone', 'undone', v_kind, 'card', c.id, 'version', c.current_version, 'step', p.step);
end $$;

-- Reopens a stuck card at the same step. If it was waiting on a question, the note is the answer.
create function resolve(p_card bigint, p_note text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v_via text;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if c.status <> 'stuck' then perform refuse('not_stuck', format('Card #%s is not stuck', c.id)); end if;
  perform need_text(p_note, 'answer or note');
  if c.redo_limit_hit then
    perform refuse('not_waiting', 'The Producer decides this one. You can drop it instead');
  end if;
  update questions set answer = p_note, answered_by = 'admin', answered_at = clock_timestamp()
   where card_id = c.id and answer is null;
  update cards set status = 'open', stuck_owner = null, stuck_reason = null where id = c.id;
  perform emit('card.resolved', c.source_id, c.id, c.current_version,
               jsonb_build_object('step', c.step, 'by', 'admin', 'via', v_via, 'note', p_note));
  return jsonb_build_object('result', 'resolved', 'card', c.id, 'version', c.current_version, 'step', c.step);
end $$;

-- ---------------------------------------------------------------- permissions

revoke all on all functions in schema cards from public;
revoke all on all tables in schema cards from public;

grant usage on schema cards to cards_agent, cards_listener, cards_telegram, cards_publisher, cards_admin;

grant execute on function punch, pick_moment, producer_decide, ask, my_job to cards_agent;
grant execute on function punch, my_job, post_begin, post_update to cards_publisher;
grant execute on function add_source, start_run, end_run to cards_listener;
grant execute on function save_brief, decide, undo, resolve to cards_telegram, cards_admin;
grant execute on function add_source to cards_admin;

-- Agents read only through my_job. The others read the tables, but never a token hash.
grant select on steps, settings, briefs, sources, cards, card_versions, punches, reversals, events, deliveries,
  questions, posts to cards_listener, cards_telegram, cards_publisher, cards_admin;
grant select (id, agent, source_id, card_id, version, brief_id, session_id, expires_at, started_at, ended_at,
  exit_status, cost_usd, log_path) on runs to cards_listener, cards_telegram, cards_publisher, cards_admin;
