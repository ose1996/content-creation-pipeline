-- Step 1 of the plan: the shelf, video types, the libraries, pauses, models, four platforms, and a Critic that advises.
-- Functions replaced here say what changed; the rest of each is as it was in 0001 or 0002.

set local role cards_owner;
set local search_path = cards;

-- ---------------------------------------------------------------- settings, roles and models

alter table settings
  add column critic_may_send_back boolean not null default false,   -- The admin decides this after enough agreement. No function changes it
  add column daily_runs  int not null default 40 check (daily_runs > 0),
  add column shelve_after interval not null default '3 days';

create table roles (name text primary key, ai boolean not null, renders boolean not null default false);
insert into roles values ('producer', true, false), ('editor', true, true), ('checks', false, false), ('critic', true, false),
  ('second_look', true, false), ('publisher', false, false), ('strategist', true, false), ('results', true, false);

-- The newest row of a role is its model. Only the admin adds one, and old ones stay as history.
create table role_models (
  id     bigint generated always as identity primary key,
  role   text not null references roles,
  model  text not null check (btrim(model) <> ''),
  set_by text not null,
  set_at timestamptz not null default clock_timestamp()
);
insert into role_models (role, model, set_by) values
  ('producer', 'claude-opus-5-6', 'plan'), ('editor', 'claude-opus-5-6', 'plan'), ('strategist', 'claude-opus-5-6', 'plan'),
  ('critic', 'claude-sonnet-5-6', 'plan'), ('second_look', 'claude-sonnet-5-6', 'plan'), ('results', 'claude-haiku-5-5', 'build');

create function current_model(p_role text) returns text language sql stable as $$
  select coalesce((select m.model from cards.role_models m where m.role = p_role order by m.id desc limit 1),
                  (select 'none (code)' from cards.roles r where r.name = p_role and not r.ai))
$$;

update steps set proof = 'Start, end, the one point it makes, why it fits the brief, the hook, the video type' where step = 2;
update steps set proof = 'Clip path, SHA-256, duration, summary of the edit, post copy, footage used' where step = 3;
update steps set proof = 'Pass or would send back, and one clear reason' where step = 5;

-- ---------------------------------------------------------------- wider lists of allowed words

alter table events drop constraint events_type_check;
alter table events add constraint events_type_check check (type in (
  'source.received', 'card.created', 'clip.edited', 'clip.checked', 'clip.reviewed', 'redo.requested', 'redo.limit_reached',
  'clip.ready', 'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone', 'clip.posted', 'needs.admin', 'card.resolved',
  'run.failed', 'brief.saved', 'copy.revised', 'card.stuck',
  'source.added', 'clip.shelved', 'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed', 'cap.reached',
  'checkin.needed', 'post.retry'));
alter table cards drop constraint cards_status_check;
alter table cards add constraint cards_status_check check (status in ('open', 'held', 'stuck', 'dropped', 'shelved', 'posted'));
alter table punches drop constraint punches_result_check;
alter table punches add constraint punches_result_check check (result in
  ('pass', 'redo', 'drop', 'stuck', 'hold', 'sent_anyway', 'shelve', 'would_send_back', 'no_review'));
alter table posts drop constraint posts_platform_check;
alter table posts add constraint posts_platform_check check (platform in ('tiktok', 'youtube', 'instagram', 'facebook'));
alter table posts add column attempts int not null default 1,
                  add column absent_at timestamptz, add column absent_proof jsonb;   -- looked, and no post was there
alter table runs drop constraint runs_agent_check;
alter table runs drop constraint runs_check1;
alter table runs add constraint runs_agent_check foreign key (agent) references roles,
                 add constraint runs_card_check check (agent in ('producer', 'second_look') or card_id is not null),
                 add column model text,        -- the model this run was started with
                 add column model_used text,   -- the model that answered, as reported
                 add column skills text,       -- each skill's name, version and hash
                 add column turns int;

-- ---------------------------------------------------------------- video types, and cards made of several stretches

create table video_types (
  name     text primary key,
  about    text not null,
  physique text not null check (physique in ('opens', 'optional', 'subject'))   -- opens: always starts on their physique
);
insert into video_types values
  ('talking_head',     'Their face and words lead; footage only where it shows what they mean', 'optional'),
  ('room_talking_head','The creator on camera, title and captions, little or no extra footage', 'optional'),
  ('live_lift',        'A full set, with their explanation over it if they gave one', 'optional'),
  ('live_moment',      'Mindset, a question answered or a conversation: the whole exchange', 'optional'),
  ('voiceover',        'A narration they recorded on purpose, with matching footage', 'optional'),
  ('meal',             'Physique, the food, their reason', 'opens'),
  ('diet_talk',        'The creator talking about food or diet', 'opens'),
  ('day_of_eating',    'Each meal of a day in order', 'opens'),
  ('physique_checkin', 'Their physique throughout, with the date', 'subject'),
  ('then_vs_now',      'The same pose or lift on two real dates', 'subject');

alter table sources
  add column kind text not null default 'live' check (kind in ('live', 'talking_head', 'voiceover', 'broll')),
  add column filmed_at timestamptz,
  add column origin jsonb not null default '{}';           -- where the untouched original is: Drive id, folder, size, md5

alter table cards add column type text not null default 'live_moment' references video_types,
                  add column plan jsonb not null default '{}';   -- the hook, why someone stays, physique and why, notes
create unique index one_replacement on cards (replaces) where replaces is not null;

create table card_stretches (
  card_id   bigint not null references cards,
  n         int not null,
  source_id bigint not null references sources,
  start_s   numeric not null check (start_s >= 0),
  end_s     numeric not null,
  use       text not null check (use in ('voice', 'picture', 'both')),
  note      text not null default '',
  primary key (card_id, n),
  check (end_s > start_s)
);

-- ---------------------------------------------------------------- the libraries

create table footage (
  id        bigint generated always as identity primary key,
  source_id bigint not null references sources,
  kind      text not null check (kind in ('physique', 'lift', 'meal', 'other')),
  start_s   numeric not null check (start_s >= 0),
  end_s     numeric not null,
  label     text not null default '',                      -- the exercise, meal or pose
  view      text check (view in ('front', 'back', 'side')),
  filmed_at timestamptz,
  details   jsonb not null default '{}',                   -- outfit, weight from the file name, before or after training
  added_at  timestamptz not null default clock_timestamp(),
  unique (source_id, kind, start_s, end_s),
  check (end_s > start_s)
);

create table lines (                                       -- everything they said, from the saved transcripts
  id        bigint generated always as identity primary key,
  source_id bigint not null references sources,
  start_s   numeric not null,
  end_s     numeric not null,
  words     text not null,
  topic     text,
  search    tsvector generated always as (to_tsvector('english', words)) stored
);
create index on lines using gin (search);
create index on lines (source_id, start_s);

create table uses (                                        -- which seconds of which video went into which version
  card_id    bigint not null,
  version    int not null,
  source_id  bigint not null references sources,
  footage_id bigint references footage,
  start_s    numeric not null,
  end_s      numeric not null,
  how        text not null check (how in ('voice', 'picture')),
  used_at    timestamptz not null default clock_timestamp(),
  foreign key (card_id, version) references card_versions
);
create index on uses (source_id);

create table shelf (
  id           bigint generated always as identity primary key,
  source_id    bigint not null references sources,
  card_id      bigint references cards,                    -- set when a card was shelved, not only a moment
  kind         text not null check (kind in ('clip', 'live_audio', 'footage')),
  label        text not null check (btrim(label) <> ''),
  start_s      numeric not null,
  end_s        numeric not null,
  point        text not null default '',
  type         text not null references video_types,
  reason       text not null check (btrim(reason) <> ''),
  tried        text not null default '',
  rescue       text not null default '',
  use_by       date,                                       -- for a line that stops being true, such as "next year"
  state        text not null default 'shelved' check (state in ('shelved', 'dropped', 'returned')),
  look         text check (look in ('waiting', 'agreed', 'make', 'failed')),   -- one second look; null when none is due
  look_note    text,
  added_by     text not null,
  run_id       bigint references runs,
  created_at   timestamptz not null default clock_timestamp(),
  returned_card bigint references cards,
  check (end_s > start_s)
);

-- Everything on their profiles, whoever posted it, and one snapshot of its numbers a day. Missing numbers stay null.
create table published (
  id         bigint generated always as identity primary key,
  platform   text not null check (platform in ('tiktok', 'youtube', 'instagram', 'facebook')),
  key        text not null,                                -- the platform's own id for the post
  url        text not null,
  title      text,
  caption    text,
  posted_at  timestamptz,
  duration_s numeric,
  lesson     text,
  card_id    bigint references cards,
  unique (platform, key)
);
create table results (
  published_id bigint not null references published,
  day          date not null,
  numbers      jsonb not null,
  taken_at     timestamptz not null default clock_timestamp(),
  primary key (published_id, day)
);
create table account_results (
  platform text not null, day date not null, numbers jsonb not null, taken_at timestamptz not null default clock_timestamp(),
  primary key (platform, day)
);

-- ---------------------------------------------------------------- upkeep the listener keeps track of

create table pauses (                                      -- one row per cause, not per clip
  id         bigint generated always as identity primary key,
  kind       text not null check (kind in ('usage_limit', 'signed_out', 'outage', 'model', 'disk')),
  model      text,                                         -- for "model": only roles on this model wait
  reason     text not null,
  started_at timestamptz not null default clock_timestamp(),
  retry_at   timestamptz not null,
  tries      int not null default 1,
  ended_at   timestamptz
);
create table chores (name text primary key, started_at timestamptz, ok_at timestamptz, failures int not null default 0,
                     error text, note text);
create table arrivals (                                    -- each file seen in a watched Drive folder
  drive_id  text primary key,
  folder    text not null,
  name      text not null,
  size      bigint,
  state     text not null check (state in ('done', 'failed')),
  source_id bigint references sources,
  error     text,
  tries     int not null default 1,
  seen_at   timestamptz not null default clock_timestamp()
);

-- ---------------------------------------------------------------- changed helpers

-- Now with Instagram and Facebook.
create or replace function check_copy(p_copy jsonb) returns text language plpgsql as $$
declare k text; v jsonb;
begin
  if jsonb_typeof(p_copy) is distinct from 'object' or p_copy = '{}' then
    perform refuse('bad_proof', '"copy" must have an entry for at least one platform');
  end if;
  for k, v in select * from jsonb_each(p_copy) loop
    if k not in ('tiktok', 'youtube', 'instagram', 'facebook') then
      perform refuse('bad_proof', format('Unknown platform "%s" in copy', k));
    end if;
    if jsonb_typeof(v) <> 'object' then perform refuse('bad_proof', format('Copy for %s must be an object', k)); end if;
    if jsonb_typeof(v -> 'title') is distinct from 'string' or btrim(v ->> 'title') = ''
       or jsonb_typeof(v -> 'caption') is distinct from 'string' or btrim(v ->> 'caption') = ''
       or jsonb_typeof(v -> 'hashtags') is distinct from 'array' then
      perform refuse('bad_proof', format('Copy for %s needs a title, a caption and a list of hashtags', k));
    end if;
  end loop;
  return encode(sha256(convert_to(p_copy::text, 'UTF8')), 'hex');
end $$;

-- A review that would send the clip back, or that never came, also opens the admin's step.
create or replace function is_passed(p_card bigint, p_version int, p_step int) returns boolean language sql stable as $$
  select exists (select 1 from cards.punches p
    where p.card_id = p_card and p.version = p_version and p.step = p_step
      and p.result in ('pass', 'sent_anyway', 'would_send_back', 'no_review')
      and not exists (select 1 from cards.reversals v where v.punch_id = p.id))
$$;

-- Do two stretches of one video share more than half of the shorter one?
create function same_moment(a1 numeric, a2 numeric, b1 numeric, b2 numeric) returns boolean language sql immutable as $$
  select least(a2, b2) - greatest(a1, b1) > 0.5 * least(a2 - a1, b2 - b1)
$$;

-- The Editor owns the copy, so every redo opens step 3. A copy redo keeps the finished video.
create or replace function open_redo(c cards, p_actor text, p_via text, p_run bigint, p_scope text, p_proof jsonb, p_reason text)
returns jsonb language plpgsql as $$
declare
  old card_versions;
  v_new int := c.current_version + 1;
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
  perform carry(c.id, c.current_version, v_new, 2);
  update cards set current_version = v_new, step = 3, status = 'open', stuck_owner = null, stuck_reason = null,
         redo_limit_hit = false where id = c.id;
  perform emit('redo.requested', c.source_id, c.id, v_new,
               jsonb_build_object('scope', p_scope, 'reason', p_reason, 'by', p_actor, 'from_version', c.current_version));
  return jsonb_build_object('result', 'redo', 'punch', v_punch, 'card', c.id, 'version', v_new, 'step', 3);
end $$;

-- Four more checks; scores are optional notes that never decide; "would send back" says when, what and how to fix it.
create or replace function check_proof(c cards, p_step int, p_result text, p_proof jsonb) returns jsonb language plpgsql as $$
declare
  ver card_versions;
  v_name text;
  v_item jsonb;
  v_failed int := 0;
begin
  select * into ver from card_versions where card_id = c.id and version = c.current_version;

  if p_step = 3 then
    perform need_text(p_proof ->> 'clip_path', 'clip_path');
    perform need_text(p_proof ->> 'summary', 'summary');
    if need_number(p_proof, 'duration_s') <= 0 then perform refuse('bad_proof', '"duration_s" must be above 0'); end if;
    if coalesce(p_proof ->> 'video_sha256', '') !~ '^[0-9a-f]{64}$' then
      perform refuse('bad_proof', '"video_sha256" must be a SHA-256');
    end if;
    if jsonb_typeof(p_proof -> 'used') is distinct from 'array' or jsonb_array_length(p_proof -> 'used') = 0 then
      perform refuse('bad_proof', '"used" must list the stretches of footage and sound in the clip');
    end if;
    for v_item in select * from jsonb_array_elements(p_proof -> 'used') loop
      if need_number(v_item, 'end_s') <= need_number(v_item, 'start_s') or coalesce(v_item ->> 'how', '') not in ('voice', 'picture')
         or not exists (select 1 from sources where id = need_number(v_item, 'source')::bigint) then
        perform refuse('bad_proof', 'Each stretch in "used" needs a known source, start_s, end_s, and how: voice or picture');
      end if;
    end loop;

  elsif p_step = 4 then
    if p_proof ->> 'video_sha256' is distinct from ver.video_sha256 then
      perform refuse('bad_proof', 'The checked file is not the file the Editor submitted');
    end if;
    foreach v_name in array array['opens', 'format', 'audio_present', 'lengths_match', 'motion', 'last_word', 'hash', 'captions',
                                  'copy_rules', 'whole_sentences', 'planned_words', 'set_unbroken', 'physique_fade'] loop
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

  elsif p_step = 5 and p_result in ('redo', 'would_send_back') then
    if jsonb_typeof(p_proof -> 'defects') is distinct from 'array' or jsonb_array_length(p_proof -> 'defects') = 0 then
      perform refuse('bad_proof', '"defects" must name at least one real defect');
    end if;
    for v_item in select * from jsonb_array_elements(p_proof -> 'defects') loop
      perform need_number(v_item, 'at_seconds');
      perform need_text(v_item ->> 'what', 'what');
      perform need_text(v_item ->> 'smallest_fix', 'smallest_fix');
    end loop;
  end if;
  return p_proof;
end $$;

create function post_key(p_platform text, p_url text) returns text language sql immutable as $$
  select coalesce(case p_platform
    when 'youtube'   then substring(p_url from '(?:v=|shorts/|youtu\.be/|embed/)([\w-]{11})')
    when 'tiktok'    then substring(p_url from '/video/(\d+)')
    when 'instagram' then substring(p_url from '/(?:reel|reels|p|tv)/([\w-]+)')
    when 'facebook'  then substring(p_url from '(\d{8,})(?!.*\d{8,})') end, split_part(p_url, '?', 1))
$$;

-- Changes: the Critic advises, the copy comes with the edit, the stretches used are kept, and a finished post joins the
-- list of everything published. Step 2 is only punched when a card is made.
create or replace function do_punch(c cards, p_version int, p_step int, p_actor text, p_via text, p_run bigint,
                         p_result text, p_scope text, p_proof jsonb, p_reason text) returns jsonb language plpgsql as $$
declare
  ver card_versions;
  v_owner text;
  v_proof jsonb := coalesce(p_proof, '{}');
  v_hash text;
  v_time timestamptz;
  v_id bigint;
begin
  if jsonb_typeof(v_proof) <> 'object' then perform refuse('bad_proof', 'Proof must be a JSON object'); end if;
  if c.status in ('dropped', 'shelved', 'posted') then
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
  if p_result is null or p_result not in ('pass', 'redo', 'stuck', 'hold', 'would_send_back')
     or (p_result = 'redo' and p_step not in (4, 5, 6)) or (p_result = 'hold' and p_step <> 6)
     or (p_result = 'would_send_back' and p_step <> 5) then
    perform refuse('bad_result', format('"%s" is not allowed at step %s', p_result, p_step));
  end if;
  if p_step = 5 and p_result = 'redo' and not (select critic_may_send_back from settings) then
    perform refuse('critic_advises', 'The Critic only advises. Punch "would_send_back"; the clip still goes to the admin with your note');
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

  -- pass, or the Critic's "would send back"
  select * into ver from card_versions where card_id = c.id and version = c.current_version;
  if p_step = 3 then
    v_proof := check_proof(c, 3, 'pass', v_proof);
    if ver.redo_scope = 'copy' and v_proof ->> 'video_sha256' is distinct from ver.video_sha256 then
      perform refuse('bad_proof', 'Only the copy was sent back, so the video stays the same');
    end if;
    if v_proof ? 'copy' then
      v_hash := check_copy(v_proof -> 'copy');
    elsif ver.copy_hash is not null then
      v_hash := ver.copy_hash;
    else
      perform refuse('bad_proof', '"copy" is missing: the Editor hands it over with the edit');
    end if;
    perform check_not_repeat(c.id, c.current_version, v_proof ->> 'video_sha256', v_hash);
    update card_versions set clip_path = v_proof ->> 'clip_path', video_sha256 = v_proof ->> 'video_sha256',
           duration_s = (v_proof ->> 'duration_s')::numeric, notes = v_proof ->> 'summary',
           copy = coalesce(v_proof -> 'copy', copy), copy_hash = v_hash
     where card_id = c.id and version = c.current_version;
    insert into uses (card_id, version, source_id, footage_id, start_s, end_s, how)
    select c.id, c.current_version, (u ->> 'source')::bigint, (u ->> 'footage')::bigint, (u ->> 'start_s')::numeric,
           (u ->> 'end_s')::numeric, u ->> 'how' from jsonb_array_elements(v_proof -> 'used') u;
  elsif p_step in (4, 5) then
    v_proof := check_proof(c, p_step, p_result, v_proof);
    if p_step = 5 then perform need_text(p_reason, 'reason'); end if;
    if p_result = 'would_send_back' then
      update card_versions set critic_not_satisfied = p_reason where card_id = c.id and version = c.current_version;
    end if;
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
    insert into published (platform, key, url, title, caption, posted_at, duration_s, lesson, card_id)
    select p.platform, post_key(p.platform, p.live_url), p.live_url, p.copy ->> 'title', p.copy ->> 'caption', p.updated_at,
           ver.duration_s, c.point, c.id from posts p where p.card_id = c.id and p.state = 'live'
    on conflict (platform, key) do update set card_id = excluded.card_id, lesson = excluded.lesson;
  else
    perform refuse('bad_result', 'Steps 1 and 2 are punched when a card is created');
  end if;

  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, p_step, p_actor, p_via, p_result, v_proof, p_reason, p_run) returning id into v_id;
  update cards set step = least(p_step + 1, 7), status = case when p_step = 7 then 'posted' else 'open' end where id = c.id;
  perform emit((array['clip.edited', 'clip.checked', 'clip.reviewed', 'clip.approved', 'clip.posted'])[p_step - 2],
               c.source_id, c.id, c.current_version, jsonb_build_object('punch', v_id));
  if p_step = 5 then
    perform emit('clip.ready', c.source_id, c.id, c.current_version, case when p_result = 'would_send_back'
      then jsonb_build_object('critic', 'would_send_back', 'defects', v_proof -> 'defects') else '{"critic": "pass"}' end);
  end if;
  return jsonb_build_object('result', p_result, 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', p_step);
end $$;

-- ---------------------------------------------------------------- making a card

create function add_stretches(p_card bigint, p_source bigint, p_stretches jsonb) returns void language plpgsql as $$
declare x jsonb; n int := 0; s sources;
begin
  if jsonb_typeof(p_stretches) is distinct from 'array' then perform refuse('bad_proof', '"stretches" must be a list'); end if;
  for x in select * from jsonb_array_elements(p_stretches) loop
    n := n + 1;
    select * into s from sources where id = coalesce((x ->> 'source')::bigint, p_source);
    if not found then perform refuse('bad_proof', format('Stretch %s is from a video that is not here', n)); end if;
    if need_number(x, 'start_s') < 0 or need_number(x, 'end_s') <= need_number(x, 'start_s') or need_number(x, 'end_s') > s.duration_s
       or coalesce(x ->> 'use', '') not in ('voice', 'picture', 'both') then
      perform refuse('bad_proof', format('Stretch %s needs a start and end inside its video, and use: voice, picture or both', n));
    end if;
    insert into card_stretches values (p_card, n, s.id, (x ->> 'start_s')::numeric, (x ->> 'end_s')::numeric, x ->> 'use',
                                       coalesce(x ->> 'note', ''));
  end loop;
end $$;

-- Steps 1 and 2 together. Used when the Producer picks, when the admin brings something back and after a second look.
create function make_card(s sources, p_brief bigint, p_label text, p_start numeric, p_end numeric, p_point text, p_why text,
                          p_type text, p_plan jsonb, p_time timestamptz, p_replaces bigint, p_actor text, p_via text, p_run bigint)
returns jsonb language plpgsql as $$
declare v_card bigint; v_id bigint; t video_types; v_plan jsonb := coalesce(p_plan, '{}');
begin
  if p_start is null or p_end is null or p_start < 0 or p_end <= p_start or p_end > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_label, 'label');
  perform need_text(p_point, 'point');
  perform need_text(p_why, 'why it fits the brief');
  select * into t from video_types where name = p_type;
  if not found then perform refuse('bad_proof', format('There is no video type "%s"', p_type)); end if;
  if t.physique = 'opens' then
    v_plan := v_plan || '{"physique": true, "physique_why": "This type always opens on their physique"}';
  elsif t.physique = 'subject' then
    v_plan := v_plan || '{"physique": false, "physique_why": "Their physique is the whole clip"}';
  elsif coalesce((v_plan ->> 'physique')::boolean, false) then
    perform need_text(v_plan ->> 'physique_why', 'physique_why');
  else
    v_plan := v_plan || '{"physique": false}';
  end if;

  insert into cards (source_id, brief_id, label, start_s, end_s, point, step, replaces, type, plan)
  values (s.id, p_brief, p_label, p_start, p_end, p_point, 3, p_replaces, t.name, v_plan - 'stretches') returning id into v_card;
  insert into card_versions (card_id, version, proposed_time) values (v_card, 1, p_time);
  perform add_stretches(v_card, s.id, coalesce(v_plan -> 'stretches', '[]'));
  insert into punches (card_id, version, step, actor, via, result, proof, created_at)
  values (v_card, 1, 1, 'watcher', 'source', 'pass',
          jsonb_build_object('source_id', s.id, 'content_hash', s.content_hash), s.received_at);
  insert into punches (card_id, version, step, actor, via, result, proof, run_id)
  values (v_card, 1, 2, p_actor, p_via, 'pass', v_plan ||
          jsonb_build_object('start_s', p_start, 'end_s', p_end, 'point', p_point, 'why', p_why, 'type', t.name), p_run)
  returning id into v_id;
  perform emit('card.created', s.id, v_card, 1, jsonb_build_object('replaces', p_replaces));
  return jsonb_build_object('result', 'pass', 'punch', v_id, 'card', v_card, 'version', 1, 'step', 2);
end $$;

-- p_plan: hook, stay (why someone would), stretches [{source, start_s, end_s, use, note}], physique, physique_why, notes.
-- A moment that is already a card or on the shelf is refused, so a Producer that starts again after a crash cannot double it.
drop function pick_moment(text, text, numeric, numeric, text, text, jsonb, timestamptz, bigint);
create function pick_moment(p_token text, p_label text, p_start numeric, p_end numeric, p_point text, p_why text, p_type text,
                            p_plan jsonb, p_proposed_time timestamptz default null, p_replaces bigint default null)
returns jsonb language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; s sources; old cards; v_same bigint; v jsonb;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer picks moments'); end if;
  select * into s from sources where id = r.source_id for update;            -- two Producers on one video take turns
  perform need_text(p_plan ->> 'hook', 'hook');
  perform need_text(p_plan ->> 'stay', 'stay');
  if p_replaces is not null then
    if exists (select 1 from cards where replaces = p_replaces) then
      perform refuse('already_replaced', format('Card #%s already has a replacement', p_replaces));
    end if;
    old := lock_card(p_replaces);
    perform check_cover(r, old, old.current_version);
    if old.status <> 'stuck' or old.stuck_owner <> 'producer' then
      perform refuse('not_waiting', format('Card #%s is not waiting for the Producer', old.id));
    end if;
  end if;
  select id into v_same from cards c where c.source_id = s.id and c.id is distinct from p_replaces
     and same_moment(c.start_s, c.end_s, p_start, p_end) order by id limit 1;
  if found then perform refuse('same_moment', format('Card #%s already covers this moment', v_same)); end if;
  select id into v_same from shelf h where h.source_id = s.id and h.kind = 'clip' and h.state <> 'returned'
     and same_moment(h.start_s, h.end_s, p_start, p_end) order by id limit 1;
  if found then perform refuse('same_moment', format('This moment is already on the shelf as %s', v_same)); end if;

  v := make_card(s, r.brief_id, p_label, p_start, p_end, p_point, p_why, p_type, p_plan, p_proposed_time, p_replaces,
                 'producer', 'run', r.id);
  if p_replaces is not null then
    perform set_dropped(old, 'producer', 'run', r.id, format('Replaced by card #%s', v ->> 'card'));
  end if;
  return v;
end $$;

-- ---------------------------------------------------------------- the shelf

-- Puts a card on the shelf as it is now. Returns the shelf number.
create function shelve_card(c cards, p_actor text, p_via text, p_run bigint, p_reason text, p_tried text, p_rescue text,
                            p_look text) returns bigint language plpgsql as $$
declare v_id bigint;
begin
  perform need_text(p_reason, 'reason');
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card');
  end if;
  insert into punches (card_id, version, step, actor, via, result, reason, run_id, proof)
  values (c.id, c.current_version, c.step, p_actor, p_via, 'shelve', p_reason, p_run,
          jsonb_build_object('redo_limit_hit', c.redo_limit_hit, 'status', c.status));
  insert into shelf (source_id, card_id, kind, label, start_s, end_s, point, type, reason, tried, rescue, look, added_by, run_id)
  values (c.source_id, c.id, 'clip', c.label, c.start_s, c.end_s, c.point, c.type, p_reason, coalesce(p_tried, ''),
          coalesce(p_rescue, ''), p_look, p_actor, p_run) returning id into v_id;
  update cards set status = 'shelved', stuck_owner = null, stuck_reason = null, redo_limit_hit = false where id = c.id;
  perform emit('clip.shelved', c.source_id, c.id, c.current_version, jsonb_build_object('shelf', v_id, 'reason', p_reason));
  if p_look = 'waiting' then perform emit('shelf.second_look', c.source_id, null, null, jsonb_build_object('shelf', v_id)); end if;
  return v_id;
end $$;

-- The Producer sets a moment or a waiting card aside. p_item: label, start_s, end_s, point, type, kind, reason, tried, rescue,
-- use_by, and off_direction: true for a drop. Saving live audio or footage is not a rejection, so it gets no second look.
create function shelve(p_token text, p_item jsonb, p_card bigint default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; s sources; v_id bigint; v_kind text := coalesce(p_item ->> 'kind', 'clip');
        v_drop boolean := coalesce((p_item ->> 'off_direction')::boolean, false);
begin
  r := run_for(p_token);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer sets moments aside'); end if;
  perform need_text(p_item ->> 'reason', 'reason');
  if v_kind = 'clip' and not v_drop then
    perform need_text(p_item ->> 'tried', 'tried');
    perform need_text(p_item ->> 'rescue', 'rescue');
  end if;
  if p_card is not null then
    c := lock_card(p_card);
    perform check_cover(r, c, c.current_version);
    if c.status <> 'stuck' or c.stuck_owner <> 'producer' then
      perform refuse('not_waiting', format('Card #%s is not waiting for the Producer', c.id));
    end if;
    if v_drop then perform refuse('bad_result', 'Use the drop choice for a card that does not fit the direction'); end if;
    v_id := shelve_card(c, 'producer', 'run', r.id, p_item ->> 'reason', p_item ->> 'tried', p_item ->> 'rescue', 'waiting');
    return jsonb_build_object('result', 'shelved', 'shelf', v_id, 'card', c.id);
  end if;
  select * into s from sources where id = r.source_id for update;
  if need_number(p_item, 'start_s') < 0 or need_number(p_item, 'end_s') <= need_number(p_item, 'start_s')
     or need_number(p_item, 'end_s') > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_item ->> 'label', 'label');
  select id into v_id from shelf h where h.source_id = s.id and h.kind = v_kind
     and same_moment(h.start_s, h.end_s, (p_item ->> 'start_s')::numeric, (p_item ->> 'end_s')::numeric) limit 1;
  if found then perform refuse('same_moment', format('This is already on the shelf as %s', v_id)); end if;
  insert into shelf (source_id, kind, label, start_s, end_s, point, type, reason, tried, rescue, use_by, state, look, added_by, run_id)
  values (s.id, v_kind, p_item ->> 'label', (p_item ->> 'start_s')::numeric, (p_item ->> 'end_s')::numeric,
          coalesce(p_item ->> 'point', ''), coalesce(p_item ->> 'type', 'live_moment'), p_item ->> 'reason',
          coalesce(p_item ->> 'tried', ''), coalesce(p_item ->> 'rescue', ''), (p_item ->> 'use_by')::date,
          case when v_drop then 'dropped' else 'shelved' end, case when v_kind = 'clip' and not v_drop then 'waiting' end,
          'producer', r.id) returning id into v_id;
  if v_kind = 'clip' and not v_drop then
    perform emit('shelf.second_look', s.id, null, null, jsonb_build_object('shelf', v_id));
  end if;
  return jsonb_build_object('result', case when v_drop then 'dropped' else 'shelved' end, 'shelf', v_id);
end $$;

-- Takes something off the shelf: a moment becomes a card, a shelved card goes back to work.
create function from_shelf(h shelf, p_brief bigint, p_note text, p_start numeric, p_end numeric, p_label text,
                           p_actor text, p_via text, p_run bigint) returns jsonb language plpgsql as $$
declare s sources; c cards; p punches; v jsonb;
begin
  if h.state = 'returned' then perform refuse('not_waiting', format('Shelf %s was already brought back', h.id)); end if;
  if h.kind <> 'clip' then perform refuse('bad_result', 'This is saved audio or footage, not a clip'); end if;
  if h.card_id is null then
    select * into s from sources where id = h.source_id;
    v := make_card(s, p_brief, coalesce(p_label, h.label), coalesce(p_start, h.start_s), coalesce(p_end, h.end_s),
                   coalesce(nullif(h.point, ''), h.label), p_note, h.type,
                   jsonb_build_object('hook', '', 'notes', p_note, 'from_shelf', h.id, 'physique', false), null, null, p_actor, p_via, p_run);
  else
    c := lock_card(h.card_id);
    if c.status <> 'shelved' then perform refuse('not_waiting', format('Card #%s is not on the shelf', c.id)); end if;
    select * into p from punches where card_id = c.id and result = 'shelve' order by id desc limit 1;
    if c.step = 6 then                                       -- it was ready and only waiting for an answer
      update cards set status = 'open' where id = c.id;
      v := jsonb_build_object('result', 'returned', 'card', c.id, 'version', c.current_version, 'step', 6);
    elsif c.step in (4, 5) then
      v := open_redo(c, p_actor, p_via, p_run, 'both', jsonb_build_object('from_shelf', h.id), p_note);
    else
      update cards set status = 'open' where id = c.id;
      perform emit('card.resolved', c.source_id, c.id, c.current_version,
                   jsonb_build_object('step', c.step, 'by', p_actor, 'via', p_via, 'note', p_note));
      v := jsonb_build_object('result', 'returned', 'card', c.id, 'version', c.current_version, 'step', c.step);
    end if;
  end if;
  update shelf set state = 'returned', returned_card = (v ->> 'card')::bigint where id = h.id;
  perform emit('shelf.returned', h.source_id, null, null, jsonb_build_object('shelf', h.id, 'card', v -> 'card', 'by', p_actor));
  return v;
end $$;

-- The one second look. "make" puts it back to work, with a better start, end or title if one was found.
create function second_look(p_token text, p_choice text, p_note text, p_start numeric default null, p_end numeric default null,
                            p_label text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; h shelf; v jsonb;
begin
  r := run_for(p_token);
  if r.agent <> 'second_look' then perform refuse('wrong_actor', 'This is for the second look'); end if;
  select x.* into h from shelf x join events e on x.id = (e.payload ->> 'shelf')::bigint where e.id = r.event_id for update of x;
  if h.look is distinct from 'waiting' then perform refuse('step_closed', 'This already had its second look'); end if;
  perform need_text(p_note, 'note');
  if p_choice = 'agree' then
    update shelf set look = 'agreed', look_note = p_note where id = h.id;
    return jsonb_build_object('result', 'agreed', 'shelf', h.id);
  elsif p_choice = 'make' then
    update shelf set look = 'make', look_note = p_note where id = h.id;
    return from_shelf(h, r.brief_id, p_note, p_start, p_end, p_label, 'second_look', 'run', r.id);
  end if;
  perform refuse('bad_result', 'Choose agree or make');
end $$;

create function bring_back(p_shelf bigint, p_note text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare h shelf; v_via text;
begin
  v_via := owner_via();
  select * into h from shelf where id = p_shelf for update;
  if not found then perform refuse('no_such_card', format('There is nothing on the shelf with number %s', p_shelf)); end if;
  perform need_text(p_note, 'note');
  if h.look = 'waiting' then update shelf set look = 'agreed', look_note = 'The admin brought it back' where id = h.id; end if;
  return from_shelf(h, (select max(id) from briefs), p_note, null, null, null, 'admin', v_via, null);
end $$;

-- The admin had shelve_after to answer. A clip they put on hold themselves stays where it is.
create function shelve_unanswered() returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; n int := 0; v_after interval;
begin
  select shelve_after into v_after from settings;
  for c in select * from cards where (status = 'open' and step = 6) or (status = 'stuck' and stuck_owner = 'admin')
           order by id for update skip locked loop
    if (select max(created_at) from events where card_id = c.id) < clock_timestamp() - v_after then
      perform shelve_card(c, 'listener', 'listener', null, 'No answer from the admin in ' || v_after, null, 'Bring it back when you want it', null);
      n := n + 1;
    end if;
  end loop;
  return n;
end $$;

-- As before, except: a replaced card stays dropped, or its moment would be made twice.
create or replace function undo(p_card bigint, p_reason text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v_via text; p punches; v_kind text; b jsonb;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card, so it cannot be undone');
  end if;
  if c.status = 'shelved' then perform refuse('nothing_to_undo', format('Card #%s is on the shelf. Use bring-back', c.id)); end if;
  if exists (select 1 from cards where replaces = c.id) then
    perform refuse('already_replaced', format('Card #%s was replaced by card #%s', c.id, (select id from cards where replaces = c.id)));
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

-- As before, plus: a shelved card is closed too.
create or replace function decide(p_card bigint, p_version int, p_result text, p_scope text default null,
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
  if c.status in ('dropped', 'shelved', 'posted') then
    perform refuse('card_closed', format('Card #%s is closed (%s)', c.id, c.status));
  end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card');
  end if;
  v_id := set_dropped(c, 'admin', v_via, null, p_reason);
  return jsonb_build_object('result', 'drop', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', c.step);
end $$;

-- ---------------------------------------------------------------- physique footage

-- Stretches the Editor may open on: filmed in the last 7 days, not from the video the last approved or posted clip used,
-- front before back, unused before used, newest first. If nothing fits, the admin is told once a day that a check-in is needed.
create function physique_for(p_token text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; v jsonb; v_last bigint;
begin
  r := run_for(p_token);
  if r.agent <> 'editor' then perform refuse('wrong_actor', 'Only the Editor chooses footage'); end if;
  select u.source_id into v_last from uses u join footage f on f.id = u.footage_id and f.kind = 'physique'
    join cards c on c.id = u.card_id and c.current_version = u.version
   where u.card_id <> r.card_id and (c.status = 'posted' or (c.status = 'open' and c.step = 7)) order by u.used_at desc limit 1;
  select coalesce(jsonb_agg(to_jsonb(x) order by x.back, x.times_used, x.filmed_at desc, x.footage), '[]') into v from (
    select f.id footage, f.source_id source, s.path, s.content_hash, s.origin, f.start_s, f.end_s, f.view, f.label, f.filmed_at, f.details,
           (coalesce(f.view, '') <> 'front')::int back,
           (select count(distinct u.card_id) from uses u join cards c on c.id = u.card_id
             where u.footage_id = f.id and u.card_id <> r.card_id and c.status not in ('dropped', 'shelved')) times_used
      from footage f join sources s on s.id = f.source_id
     where f.kind = 'physique' and f.filmed_at > clock_timestamp() - interval '7 days' and f.source_id is distinct from v_last) x;
  if v = '[]' and not exists (select 1 from events where type = 'checkin.needed' and created_at > clock_timestamp() - interval '1 day') then
    perform emit('checkin.needed', r.source_id, null, null, jsonb_build_object('card', r.card_id,
      'reason', 'No physique footage from the last 7 days that the last post did not use. Film a new check-in'));
  end if;
  return v;
end $$;

-- ---------------------------------------------------------------- libraries: filling and searching them

drop function add_source(text, text, numeric, text);
create function add_source(p_path text, p_hash text, p_duration numeric, p_transcript text default null, p_kind text default 'live',
                           p_filmed timestamptz default null, p_origin jsonb default '{}', p_look boolean default true) returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_id bigint; v_look boolean := p_look and p_kind <> 'broll';          -- B-roll never starts a post
begin
  insert into sources (path, content_hash, duration_s, transcript_path, kind, filmed_at, origin, producer_done_at, producer_note)
  values (p_path, p_hash, p_duration, p_transcript, p_kind, p_filmed, coalesce(p_origin, '{}'),
          case when not v_look then clock_timestamp() end, case when not v_look then 'Added to the library only' end)
  on conflict (content_hash) do nothing returning id into v_id;
  if v_id is null then
    select id into v_id from sources where content_hash = p_hash;
    perform refuse('source_exists', format('This video is already source %s', v_id));
  end if;
  perform emit(case when v_look then 'source.received' else 'source.added' end, v_id, null, null, jsonb_build_object('content_hash', p_hash));
  return v_id;
end $$;

-- Hands a video that is only in the library to the Producer.
create function produce(p_source bigint) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  perform owner_via();
  update sources set producer_done_at = null, producer_note = null, failed_reason = null where id = p_source and kind <> 'broll';
  if not found then perform refuse('bad_run', format('Source %s is not a video the Producer works on', p_source)); end if;
  perform emit('source.received', p_source, null, null, '{"asked": true}');
end $$;

create function add_footage(p_source bigint, p_kind text, p_start numeric, p_end numeric, p_label text default '',
                            p_view text default null, p_filmed timestamptz default null, p_details jsonb default '{}') returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_id bigint; s sources;
begin
  select * into s from sources where id = p_source;
  if not found or p_start < 0 or p_end <= p_start or p_end > s.duration_s + 0.1 then
    perform refuse('bad_proof', 'Footage needs a known video and a start and end inside it');
  end if;
  insert into footage (source_id, kind, start_s, end_s, label, view, filmed_at, details)
  values (s.id, p_kind, p_start, p_end, coalesce(p_label, ''), p_view, coalesce(p_filmed, s.filmed_at), coalesce(p_details, '{}'))
  on conflict (source_id, kind, start_s, end_s) do update set label = excluded.label, view = excluded.view, details = excluded.details
  returning id into v_id;
  return v_id;
end $$;

-- p_lines: [[start, end, "words"], ...]. A video's lines are written once.
create function add_lines(p_source bigint, p_lines jsonb) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare n int;
begin
  if exists (select 1 from lines where source_id = p_source) then return 0; end if;
  insert into lines (source_id, start_s, end_s, words)
  select p_source, (x ->> 0)::numeric, (x ->> 1)::numeric, x ->> 2 from jsonb_array_elements(p_lines) x where btrim(x ->> 2) <> '';
  get diagnostics n = row_count;
  return n;
end $$;

create function set_transcript(p_source bigint, p_path text) returns void
language sql security definer set search_path = cards, pg_temp as $$
  update sources set transcript_path = p_path where id = p_source
$$;

create function library_run(p_token text) returns runs language plpgsql as $$
declare r runs;
begin
  r := run_for(p_token);
  if r.agent not in ('producer', 'editor', 'second_look') then perform refuse('wrong_actor', 'This agent does not use the library'); end if;
  return r;
end $$;

create function find_lines(p_token text, p_words text, p_limit int default 30) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  perform library_run(p_token);
  return (select coalesce(jsonb_agg(to_jsonb(x)), '[]') from (
    select l.source_id source, l.start_s, l.end_s, l.words, s.filmed_at::date said_on
      from lines l join sources s on s.id = l.source_id where l.search @@ websearch_to_tsquery('english', p_words)
     order by ts_rank(l.search, websearch_to_tsquery('english', p_words)) desc, l.id limit least(p_limit, 100)) x);
end $$;

create function find_footage(p_token text, p_kind text default null, p_words text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  perform library_run(p_token);
  return (select coalesce(jsonb_agg(to_jsonb(x)), '[]') from (
    select f.id footage, f.source_id source, s.path, s.content_hash, s.origin, f.kind, f.label, f.view, f.start_s, f.end_s,
           f.filmed_at::date filmed_on, f.details,
           (select count(distinct u.card_id) from uses u join cards c on c.id = u.card_id
             where u.source_id = f.source_id and u.how = 'picture' and same_moment(u.start_s, u.end_s, f.start_s, f.end_s)
               and c.status not in ('dropped', 'shelved')) times_used
      from footage f join sources s on s.id = f.source_id where (p_kind is null or f.kind = p_kind)
       and (p_words is null or f.label ilike '%' || p_words || '%' or f.details::text ilike '%' || p_words || '%')
     order by f.filmed_at desc nulls last, f.id limit 100) x);
end $$;

-- p_rows: [{url, title, caption, posted_at, duration_s, numbers: {...}}]. Running totals, so one snapshot a day is kept.
create function save_results(p_platform text, p_rows jsonb, p_account jsonb default null) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare x jsonb; v_id bigint; n int := 0;
begin
  for x in select * from jsonb_array_elements(p_rows) loop
    perform need_text(x ->> 'url', 'url');
    insert into published (platform, key, url, title, caption, posted_at, duration_s)
    values (p_platform, post_key(p_platform, x ->> 'url'), split_part(x ->> 'url', '?utm', 1), x ->> 'title', x ->> 'caption',
            (x ->> 'posted_at')::timestamptz, (x ->> 'duration_s')::numeric)
    on conflict (platform, key) do update set title = coalesce(excluded.title, published.title),
      caption = coalesce(excluded.caption, published.caption), posted_at = coalesce(excluded.posted_at, published.posted_at),
      duration_s = coalesce(excluded.duration_s, published.duration_s)
    returning id into v_id;
    insert into results (published_id, day, numbers) values (v_id, current_date, coalesce(x -> 'numbers', '{}'))
    on conflict (published_id, day) do update set numbers = excluded.numbers, taken_at = clock_timestamp();
    n := n + 1;
  end loop;
  if p_account is not null then
    insert into account_results (platform, day, numbers) values (p_platform, current_date, p_account)
    on conflict (platform, day) do update set numbers = excluded.numbers, taken_at = clock_timestamp();
  end if;
  return n;
end $$;

-- ---------------------------------------------------------------- posting again after a clear failure

-- The Publisher looked for the post and says what it searched. Only a clear absence allows another try.
create function post_absent(p_token text, p_card bigint, p_version int, p_platform text, p_proof jsonb) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; v posts;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher looks posts up'); end if;
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found then perform refuse('not_sent', 'There is no such post'); end if;
  if v.state not in ('failed', 'unclear') then perform refuse('bad_result', format('This post is %s', v.state)); end if;
  perform need_text(p_proof ->> 'searched_from', 'searched_from');
  perform need_text(p_proof ->> 'searched_to', 'searched_to');
  perform need_number(p_proof, 'posts_seen');
  if need_number(p_proof, 'matches') <> 0 then perform refuse('already_sent', 'A matching post was found, so this is not absent'); end if;
  if (p_proof ->> 'searched_from')::timestamptz > v.scheduled_time or (p_proof ->> 'searched_to')::timestamptz < v.scheduled_time then
    perform refuse('bad_proof', 'The search must cover the time the post was planned for');
  end if;
  update posts set state = 'failed', absent_at = clock_timestamp(), absent_proof = p_proof where card_id = c.id and platform = p_platform;
end $$;

create function retry_post(p_card bigint, p_platform text) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare c cards; v posts;
begin
  perform owner_via();
  c := lock_card(p_card);
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found or v.state <> 'failed' then
    perform refuse('not_failed', case when v.state = 'unclear' then 'It is unclear whether this was posted. It is never sent again blindly'
                                      else format('Card #%s has no failed %s post', c.id, p_platform) end);
  end if;
  perform emit('post.retry', c.source_id, c.id, c.current_version, jsonb_build_object('platform', p_platform));
end $$;

-- As before, plus: a failed post may be sent again within 10 minutes of a look that found nothing there.
create or replace function post_begin(p_token text, p_card bigint, p_version int, p_platform text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; c cards; a jsonb; v posts;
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
  select * into v from posts where card_id = c.id and platform = p_platform;
  if found then
    if v.state <> 'failed' then perform refuse('already_sent', format('Card #%s already has a %s post', c.id, p_platform)); end if;
    if v.absent_at is null or v.absent_at < clock_timestamp() - interval '10 minutes' then
      perform refuse('look_first', 'Look the post up first: it may only be sent again when nothing is there');
    end if;
    update posts set state = 'sending', attempts = attempts + 1, absent_at = null, external_id = null, last_response = null,
           scheduled_time = greatest(scheduled_time, clock_timestamp()), updated_at = clock_timestamp()
     where card_id = c.id and platform = p_platform;
  else
    insert into posts (card_id, platform, version, state, copy, scheduled_time)
    values (c.id, p_platform, c.current_version, 'sending', a -> 'copy' -> p_platform, (a ->> 'post_time')::timestamptz);
  end if;
  return a || jsonb_build_object('platform', p_platform);
end $$;

-- ---------------------------------------------------------------- the queue

-- New here: the second look, and a failed post that the admin wants tried again.
create or replace function job_for(p_event bigint) returns table (agent text, step int) language plpgsql stable as $$
declare e events; c cards;
        v_types constant text[] := array['card.created', 'clip.edited', 'clip.checked', 'clip.approved', 'redo.requested', 'copy.revised',
                                         'redo.limit_reached', 'card.stuck', 'card.resolved', 'decision.undone', 'post.retry'];
begin
  select * into e from events where id = p_event;
  if e.type = 'source.received' then
    if exists (select 1 from sources s where s.id = e.source_id and s.producer_done_at is null and s.failed_reason is null)
       and not exists (select 1 from events x where x.source_id = e.source_id and x.type = e.type and x.id > e.id) then
      return query select 'producer', 2;
    end if;
    return;
  end if;
  if e.type = 'shelf.second_look' then
    if exists (select 1 from shelf h where h.id = (e.payload ->> 'shelf')::bigint and h.look = 'waiting' and h.state = 'shelved') then
      return query select 'second_look', null::int;
    end if;
    return;
  end if;
  if e.type <> all (v_types) then return; end if;
  -- Only the newest of a card's events counts.
  if exists (select 1 from events x where x.card_id = e.card_id and x.id > e.id and x.type = any (v_types)) then return; end if;
  select * into c from cards where id = e.card_id;
  if c.status = 'stuck' and c.stuck_owner = 'producer' then
    return query select 'producer', c.step;
  elsif c.status = 'open' and c.step in (3, 4, 5, 7) then
    return query select s.actor, s.step from steps s where s.step = c.step;
  end if;
end $$;

-- Something outside the agents' control stopped work. One row per cause; telling the admin once is enough.
create function pause_work(p_kind text, p_reason text, p_model text default null, p_retry timestamptz default null) returns timestamptz
language plpgsql security definer set search_path = cards, pg_temp as $$
declare p pauses; v_at timestamptz;
begin
  perform pg_advisory_xact_lock(727402);
  select * into p from pauses where kind = p_kind and model is not distinct from p_model and ended_at is null;
  v_at := greatest(clock_timestamp() + case p_kind when 'outage' then (array[2, 5, 15, 30])[least(coalesce(p.tries, 0) + 1, 4)]
            when 'disk' then 1 else 30 end * interval '1 minute', least(p_retry, clock_timestamp() + interval '8 days'));
  if p.id is not null then
    update pauses set tries = tries + 1, retry_at = v_at, reason = p_reason where id = p.id;
  else
    insert into pauses (kind, model, reason, retry_at) values (p_kind, p_model, p_reason, v_at);
    perform emit('work.paused', null, null, null, jsonb_build_object('kind', p_kind, 'reason', p_reason, 'retry_at', v_at));
  end if;
  return v_at;
end $$;

create function resume_work(p_kinds text[], p_model text default null) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare p pauses; n int := 0;
begin
  for p in update pauses set ended_at = clock_timestamp() where ended_at is null and kind = any (p_kinds)
             and (kind <> 'model' or p_model is null or model = p_model) returning * loop
    perform emit('work.resumed', null, null, null, jsonb_build_object('kind', p.kind));
    n := n + 1;
  end loop;
  return n;
end $$;

create function runs_today() returns int language sql stable as $$
  select count(*)::int from cards.runs r join cards.roles o on o.name = r.agent where o.ai and r.started_at >= current_date
     and r.event_id is not null and coalesce(r.exit_status, '') not in ('paused', 'interrupted')
$$;

-- Changes: "paused" is nobody's failure and is never counted; the report brings the model that answered; a Critic that fails
-- twice lets the clip through without a note; a second look that fails twice leaves the clip on the shelf.
drop function finish_job(bigint, text, text, text, numeric, text);
create function finish_job(p_run bigint, p_status text, p_detail text default null, p_log text default null,
                           p_report jsonb default '{}') returns text
language plpgsql security definer set search_path = cards, pg_temp as $$
declare
  r runs; d deliveries; c cards; v_reason text; v_name text; v_ai boolean;
begin
  if p_status is null or p_status not in ('ok', 'crashed', 'timeout', 'interrupted', 'paused') then
    perform refuse('bad_run', 'A run ends ok, crashed, timeout, interrupted or paused');
  end if;
  select * into r from runs where id = p_run;
  if r.event_id is null then perform refuse('bad_run', 'That run was not started from an event'); end if;
  select ai into v_ai from roles where name = r.agent;
  select * into d from deliveries where event_id = r.event_id and consumer = 'agents' for update;
  perform 1 from sources where id = r.source_id for update;
  if r.card_id is not null then c := lock_card(r.card_id); end if;
  update runs set ended_at = clock_timestamp(), exit_status = p_status, log_path = p_log, session_id = p_report ->> 'session',
         cost_usd = (p_report ->> 'cost')::numeric, model_used = p_report ->> 'model', turns = (p_report ->> 'turns')::int
   where id = p_run and ended_at is null;
  if not found then return 'already'; end if;
  if p_status = 'ok' and v_ai then perform resume_work(array['usage_limit', 'signed_out', 'outage', 'model'], r.model); end if;

  -- A Producer that picked something and exited cleanly has finished with the source.
  if r.agent = 'producer' and r.card_id is null and p_status = 'ok'
     and (exists (select 1 from punches where run_id = r.id) or exists (select 1 from shelf where run_id = r.id)) then
    update sources set producer_done_at = clock_timestamp() where id = r.source_id and producer_done_at is null;
  end if;

  if not exists (select 1 from job_for(r.event_id)) then
    update deliveries set state = 'done', lease_expires_at = null where event_id = r.event_id and consumer = 'agents';
    return 'done';
  end if;

  if p_status = 'paused' or (p_status = 'interrupted'
       and (select count(*) from runs where event_id = r.event_id and exit_status = 'interrupted') < 6) then
    update deliveries set state = 'pending', attempts = greatest(attempts - 1, 0), lease_expires_at = null,
           last_error = coalesce(p_detail, 'The listener stopped') where event_id = r.event_id and consumer = 'agents';
    return p_status;
  end if;

  v_reason := coalesce(p_detail, case p_status when 'ok' then 'it finished without punching'
    when 'timeout' then 'it ran out of time' when 'interrupted' then 'it was interrupted too many times' else 'it crashed' end);
  perform emit('run.failed', r.source_id, r.card_id, r.version,
               jsonb_build_object('agent', r.agent, 'run', r.id, 'attempt', d.attempts, 'reason', v_reason));
  if d.attempts < 2 and p_status <> 'interrupted' then
    update deliveries set state = 'pending', lease_expires_at = null, last_error = v_reason
     where event_id = r.event_id and consumer = 'agents';
    return 'retry';
  end if;

  update deliveries set state = 'failed', lease_expires_at = null, last_error = v_reason
   where event_id = r.event_id and consumer = 'agents';
  v_name := case r.agent when 'checks' then 'The automatic checks' when 'second_look' then 'The second look'
                         else 'The ' || initcap(r.agent) end;
  v_reason := format('%s failed twice: %s', v_name, v_reason);
  if r.agent = 'second_look' then
    update shelf set look = 'failed', look_note = v_reason
     where id = (select (payload ->> 'shelf')::bigint from events where id = r.event_id);
  elsif r.agent = 'critic' then
    insert into punches (card_id, version, step, actor, via, result, reason, run_id)
    values (c.id, c.current_version, 5, 'listener', 'listener', 'no_review', v_reason, r.id);
    update cards set step = 6 where id = c.id;
    perform emit('clip.ready', c.source_id, c.id, c.current_version, jsonb_build_object('critic', 'no_review', 'reason', v_reason));
  elsif r.card_id is null then
    update sources set failed_reason = v_reason where id = r.source_id;
    perform emit('needs.admin', r.source_id, null, null, jsonb_build_object('reason', v_reason));
  else
    perform fail_card(r.card_id, r.id, v_reason);
  end if;
  return 'failed';
end $$;

-- Changes: paused roles, the daily cap, and the model on every run. While something is paused, one run tries again after
-- retry_at; the rest wait for it.
create or replace function start_next_job(p_agents jsonb) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare
  d deliveries; e events; c cards; j record; o roles; v_run bigint; v_token text; v_brief bigint; v_secs int; v_old bigint;
  v_event bigint; v_model text;
begin
  -- A lease that ran out belongs to a listener that is gone.
  for d in select * from deliveries where consumer = 'agents' and state = 'leased' and lease_expires_at < clock_timestamp()
           order by event_id for update skip locked loop
    select max(id) into v_old from runs where event_id = d.event_id and ended_at is null;
    if v_old is not null then
      perform finish_job(v_old, 'interrupted');
    else
      update deliveries set state = 'pending', lease_expires_at = null where event_id = d.event_id and consumer = 'agents';
    end if;
  end loop;

  for v_event in select event_id from deliveries where consumer = 'agents' and state = 'pending' order by event_id loop
    -- Locked one at a time: a locking loop would also lock the rows ahead and hide them from other workers.
    select * into d from deliveries where event_id = v_event and consumer = 'agents' and state = 'pending' for update skip locked;
    if not found then continue; end if;
    select * into e from events where id = d.event_id;
    if e.card_id is not null then c := lock_card(e.card_id); end if;
    select * into j from job_for(d.event_id);
    if not found then
      update deliveries set state = 'done' where event_id = d.event_id and consumer = 'agents';
      continue;
    end if;
    if not p_agents ? j.agent then continue; end if;
    -- The run that caused this event may still be closing down.
    if e.card_id is not null and exists (select 1 from runs r where r.card_id = e.card_id and r.event_id is not null
                                           and r.ended_at is null) then continue; end if;
    if e.card_id is null then select max(id) into v_brief from briefs; else v_brief := c.brief_id; end if;
    if v_brief is null then continue; end if;            -- no brief yet: the video waits, and status says so
    select * into o from roles where name = j.agent;
    v_model := current_model(j.agent);
    if v_model is null then continue; end if;
    if exists (select 1 from pauses p where p.ended_at is null and p.retry_at > clock_timestamp() and case p.kind
                 when 'disk' then o.renders when 'model' then o.ai and p.model = v_model else o.ai end) then continue; end if;
    if o.ai then
      -- One at a time from here: two workers must not both take the last run of the day, or both be the one that tries.
      perform pg_advisory_xact_lock(727402);
      if runs_today() >= (select daily_runs from settings) then
        if not exists (select 1 from events where type = 'cap.reached' and created_at >= current_date) then
          perform emit('cap.reached', null, null, null, jsonb_build_object('runs', runs_today()));
        end if;
        continue;
      end if;
      if exists (select 1 from pauses p where p.ended_at is null and p.retry_at > clock_timestamp() and p.kind <> 'disk'
                   and (p.kind <> 'model' or p.model = v_model)) then continue; end if;
      update pauses set retry_at = clock_timestamp() + interval '10 minutes'
       where ended_at is null and kind <> 'disk' and (kind <> 'model' or model = v_model);
    end if;

    v_secs := (p_agents ->> j.agent)::int;
    v_token := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
    insert into runs (agent, source_id, card_id, version, brief_id, event_id, step, model, token_hash, expires_at)
    values (j.agent, e.source_id, e.card_id, case when e.card_id is not null then c.current_version end, v_brief, e.id, j.step, v_model,
            encode(sha256(convert_to(v_token, 'UTF8')), 'hex'), clock_timestamp() + make_interval(secs => v_secs + 30))
    returning id into v_run;
    update deliveries set state = 'leased', attempts = attempts + 1,
           lease_expires_at = clock_timestamp() + make_interval(secs => v_secs + 60)
     where event_id = d.event_id and consumer = 'agents';
    return jsonb_build_object('run', v_run, 'token', v_token, 'agent', j.agent, 'seconds', v_secs, 'event', e.id, 'model', v_model,
      'source', e.source_id, 'card', e.card_id, 'version', case when e.card_id is not null then c.current_version end,
      'step', j.step, 'attempt', d.attempts + 1);
  end loop;
  return null;
end $$;

-- p_left: {"run id": seconds it still has}. The listener's clock stops while the Mac sleeps, so tokens and leases follow it.
drop function beat(int);
create function beat(p_pid int, p_left jsonb default '{}') returns void
language sql security definer set search_path = cards, pg_temp as $$
  update runs r set expires_at = clock_timestamp() + make_interval(secs => x.value::int + 30)
    from jsonb_each_text(p_left) x where r.id = x.key::bigint and r.ended_at is null;
  update deliveries d set lease_expires_at = clock_timestamp() + make_interval(secs => x.value::int + 60)
    from jsonb_each_text(p_left) x join runs r on r.id = x.key::bigint where d.event_id = r.event_id and d.state = 'leased';
  insert into listener_status (beat_at, pid) values (clock_timestamp(), p_pid)
  on conflict (only_row) do update set beat_at = excluded.beat_at, pid = excluded.pid
$$;

create function note_skills(p_run bigint, p_skills text) returns void
language sql security definer set search_path = cards, pg_temp as $$ update runs set skills = p_skills where id = p_run $$;

-- Which of these runs are working on something that was dropped or shelved meanwhile?
create function runs_to_stop(p_runs bigint[]) returns setof bigint
language sql stable security definer set search_path = cards, pg_temp as $$
  select r.id from runs r join cards c on c.id = r.card_id
   where r.id = any (p_runs) and r.ended_at is null and c.status in ('dropped', 'shelved')
  union all
  select r.id from runs r join events e on e.id = r.event_id join shelf h on h.id = (e.payload ->> 'shelf')::bigint
   where r.id = any (p_runs) and r.ended_at is null and r.agent = 'second_look' and h.look <> 'waiting' and h.look_note = 'The admin brought it back'
$$;

create function chore_started(p_name text) returns void
language sql security definer set search_path = cards, pg_temp as $$
  insert into chores (name, started_at) values (p_name, clock_timestamp()) on conflict (name) do update set started_at = excluded.started_at
$$;
create function chore_ended(p_name text, p_error text default null, p_note text default null) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare n int;
begin
  update chores set ok_at = case when p_error is null then clock_timestamp() else ok_at end, error = p_error,
         failures = case when p_error is null then 0 else failures + 1 end, note = coalesce(p_note, note)
   where name = p_name returning failures into n;
  if n = 3 then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', format('The %s job failed 3 times: %s', p_name, p_error)));
  end if;
end $$;
create function note_arrival(p_id text, p_folder text, p_name text, p_size bigint, p_source bigint, p_error text default null) returns void
language sql security definer set search_path = cards, pg_temp as $$
  insert into arrivals (drive_id, folder, name, size, state, source_id, error)
  values (p_id, p_folder, p_name, p_size, case when p_error is null then 'done' else 'failed' end, p_source, p_error)
  on conflict (drive_id) do update set state = excluded.state, source_id = excluded.source_id, error = excluded.error,
    tries = arrivals.tries + 1, seen_at = clock_timestamp()
$$;
-- Anything holding up work that belongs to no card. The same words are not repeated within a day.
create function tell_admin(p_reason text) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  if not exists (select 1 from events where type = 'needs.admin' and card_id is null and payload ->> 'reason' = p_reason
                   and created_at > clock_timestamp() - interval '1 day') then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', p_reason));
  end if;
end $$;

create function set_model(p_role text, p_model text) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_via text;
begin
  v_via := owner_via();
  if not exists (select 1 from roles where name = p_role and ai) then
    perform refuse('no_such_role', format('"%s" is not a role that uses a model', p_role));
  end if;
  perform need_text(p_model, 'model');
  insert into role_models (role, model, set_by) values (p_role, p_model, 'admin, ' || v_via);
end $$;

create function resume_now() returns int language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  perform owner_via();
  return resume_work(array['usage_limit', 'signed_out', 'outage', 'model', 'disk']);
end $$;

-- ---------------------------------------------------------------- what a run sees

-- Changes: the Producer also gets what is posted and shelved and the video types; the Editor gets the stretches; the second
-- look gets one shelf item. The Critic still gets only the clip and its copy.
create or replace function job_context(p_token text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; v jsonb;
begin
  r := run_for(p_token);
  select jsonb_build_object('agent', r.agent, 'model', r.model, 'brief', to_jsonb(b) - 'created_at',
           'source', case when r.agent <> 'critic' then to_jsonb(s) end,
           'cards', (select coalesce(jsonb_agg(
              case when r.agent = 'critic' then
                jsonb_build_object('card', c.id, 'version', cv.version, 'clip_path', cv.clip_path, 'copy', cv.copy)
              else
                to_jsonb(c) || jsonb_build_object('version', to_jsonb(cv), 'last_redo', (
                  select jsonb_build_object('by', p.actor, 'scope', p.scope, 'reason', p.reason) from punches p
                   where p.card_id = c.id and p.result = 'redo' order by p.id desc limit 1),
                  'stretches', (select coalesce(jsonb_agg(to_jsonb(x) || jsonb_build_object('path', xs.path, 'content_hash', xs.content_hash, 'origin', xs.origin,
                      'filmed_at', xs.filmed_at) order by x.n), '[]')
                    from card_stretches x join sources xs on xs.id = x.source_id where x.card_id = c.id),
                  'answers', (select jsonb_agg(jsonb_build_object('question', q.question, 'answer', q.answer) order by q.id)
                    from questions q where q.card_id = c.id and q.answer is not null))
              end order by c.id), '[]')
             from cards c join card_versions cv on cv.card_id = c.id
              and cv.version = case when r.agent = 'producer' then c.current_version else r.version end
            where c.source_id = r.source_id and (r.agent = 'producer' or c.id = r.card_id)))
    into v from briefs b, sources s where b.id = r.brief_id and s.id = r.source_id;
  if r.agent = 'producer' then
    v := v || jsonb_build_object('types', (select jsonb_agg(to_jsonb(t)) from video_types t),
      'shelf', (select coalesce(jsonb_agg(to_jsonb(h) - 'run_id'), '[]') from shelf h where h.source_id = r.source_id),
      'posted', (select coalesce(jsonb_agg(jsonb_build_object('platform', p.platform, 'title', p.title, 'caption', left(p.caption, 300),
                   'lesson', p.lesson, 'on', p.posted_at::date) order by p.posted_at desc), '[]') from published p));
  elsif r.agent = 'second_look' then
    v := v || jsonb_build_object('shelved', (select to_jsonb(h) - 'run_id' from shelf h join events e on h.id = (e.payload ->> 'shelf')::bigint
                                              where e.id = r.event_id));
  end if;
  return v;
end $$;

-- The Critic's verdict beside the admin's, for every version they decided on.
create view verdicts as
  select p.card_id, p.version, p.result critic, p.reason critic_reason, d.result admin, d.reason admin_reason,
         (p.result = 'pass') = (d.result = 'pass') agree, d.created_at decided_at
    from punches p join lateral (select x.result, x.reason, x.created_at from punches x where x.card_id = p.card_id and x.version = p.version
           and x.step = 6 and x.actor = 'admin' and x.result in ('pass', 'redo', 'drop')
           and not exists (select 1 from reversals v where v.punch_id = x.id) order by x.id desc limit 1) d on true
   where p.step = 5 and p.actor = 'critic' and p.result in ('pass', 'would_send_back');

-- ---------------------------------------------------------------- permissions

revoke all on all functions in schema cards from public;
revoke all on all tables in schema cards from public;
grant execute on function pick_moment, shelve, second_look, physique_for, find_lines, find_footage to cards_agent;
grant execute on function post_absent to cards_publisher;
grant execute on function add_source, add_footage, add_lines, set_transcript to cards_listener, cards_admin;
grant execute on function finish_job, beat, note_skills, runs_to_stop, pause_work, resume_work, shelve_unanswered, save_results,
  chore_started, chore_ended, note_arrival, tell_admin to cards_listener;
grant execute on function runs_today, current_model to cards_listener, cards_telegram, cards_admin;
grant execute on function bring_back, produce, retry_post, resume_now to cards_admin, cards_telegram;
grant execute on function set_model to cards_admin;
grant select on roles, role_models, video_types, card_stretches, footage, lines, uses, shelf, published, results, account_results,
  pauses, chores, arrivals, verdicts to cards_listener, cards_telegram, cards_publisher, cards_admin;
grant select (model, model_used, skills, turns) on runs to cards_listener, cards_telegram, cards_publisher, cards_admin;
