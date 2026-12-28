-- Making a card and punching its steps (ADR-0004). Applied at every setup (ADR-0012).

CREATE OR REPLACE FUNCTION cards.add_stretches(p_card bigint, p_source bigint, p_stretches jsonb) RETURNS void
    LANGUAGE plpgsql
    AS $$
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

-- An agent asks the admin something. The card waits; the step stays open.
CREATE OR REPLACE FUNCTION cards.ask(p_token text, p_card bigint, p_version integer, p_question text, p_at_s numeric DEFAULT NULL::numeric) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; v_q bigint; v_actor text;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if c.status in ('dropped', 'posted') then perform refuse('card_closed', format('Card #%s is closed', c.id)); end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if c.status = 'stuck' and not (r.agent = 'producer' and c.stuck_owner = 'producer') then
    perform refuse('card_stuck', format('Card #%s is already stuck: %s', c.id, c.stuck_reason));
  end if;
  select actor into v_actor from steps where step = c.step;
  if r.agent <> 'producer' and r.agent <> v_actor then
    perform refuse('wrong_actor', format('Card #%s is waiting for %s, not %s', c.id, v_actor, r.agent));
  end if;
  perform need_text(p_question, 'question');
  insert into questions (card_id, question, at_s, asked_by) values (c.id, p_question, p_at_s, r.agent) returning id into v_q;
  perform set_stuck(c, c.step, r.agent, 'run', r.id, 'admin', p_question, jsonb_build_object('question_id', v_q));
  update cards set redo_limit_hit = c.redo_limit_hit where id = c.id;      -- used up redos stay used up, so the answer goes back to the Producer
  return jsonb_build_object('result', 'stuck', 'question', v_q, 'card', c.id, 'version', c.current_version);
end $$;

CREATE OR REPLACE FUNCTION cards.carry(p_card bigint, p_from integer, p_to integer, p_step integer) RETURNS void
    LANGUAGE sql
    AS $$
  insert into cards.punches (card_id, version, step, actor, via, result, proof, reason, run_id, carried_from)
  select p.card_id, p_to, p.step, p.actor, p.via, p.result, p.proof, p.reason, p.run_id, p.id
    from cards.punches p
   where p.card_id = p_card and p.version = p_from and p.step = p_step and p.result = 'pass'
   order by p.id desc limit 1
$$;

-- The copy for each platform: a title, a caption and a list of hashtags, for known platforms only.
CREATE OR REPLACE FUNCTION cards.check_copy(p_copy jsonb) RETURNS text
    LANGUAGE plpgsql
    AS $$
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



SET default_tablespace = '';

SET default_table_access_method = heap;

-- A producer's token covers one source and its cards. Every other token covers one card and version.
CREATE OR REPLACE FUNCTION cards.check_cover(r cards.runs, c cards.cards, p_version integer) RETURNS void
    LANGUAGE plpgsql
    AS $$
begin
  if r.agent = 'producer' then
    if c.source_id <> r.source_id then
      perform refuse('out_of_scope', format('This token covers source %s, and card #%s is from another', r.source_id, c.id));
    end if;
  elsif c.id <> r.card_id or p_version is distinct from r.version then
    perform refuse('out_of_scope', format('This token covers only card #%s v%s', r.card_id, r.version));
  end if;
end $$;

-- What a step's proof must hold before the step can be punched.
CREATE OR REPLACE FUNCTION cards.check_proof(c cards.cards, p_step integer, p_result text, p_proof jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    AS $_$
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
                                  'copy_rules', 'whole_sentences', 'planned_words', 'set_unbroken', 'opener_fade', 'titles', 'topics',
                                  'live', 'dates', 'opening'] loop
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
end $_$;

-- Punches one step of a card's current version: who may punch it, whether the proof holds, and which step opens next. Each step has
-- one owner (ADR-0004); the Critic only advises. Step 2 is punched by make_card alone.
CREATE OR REPLACE FUNCTION cards.do_punch(c cards.cards, p_version integer, p_step integer, p_actor text, p_via text, p_run bigint, p_result text, p_scope text, p_proof jsonb, p_reason text) RETURNS jsonb
    LANGUAGE plpgsql
    AS $_$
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
    if coalesce(v_proof ->> 'edit_sha256', '') !~ '^[0-9a-f]{64}$' then
      perform refuse('bad_proof', '"edit_sha256" must be a SHA-256 of the edit plan');
    end if;
    perform check_not_repeat(c.id, c.current_version, v_proof ->> 'video_sha256', v_hash, v_proof ->> 'edit_sha256');
    update card_versions set clip_path = v_proof ->> 'clip_path', video_sha256 = v_proof ->> 'video_sha256',
           duration_s = (v_proof ->> 'duration_s')::numeric, notes = v_proof ->> 'summary',
           copy = coalesce(v_proof -> 'copy', copy), copy_hash = v_hash, edit_sha256 = v_proof ->> 'edit_sha256'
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
      'copy', ver.copy, 'copy_hash', ver.copy_hash, 'platforms', v_proof -> 'platforms', 'post_time', v_time,
      'tags', clip_people(c.id, c.current_version) -> 'tags');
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
               c.source_id, c.id, c.current_version, jsonb_build_object('punch', v_id) || case when p_step = 6
                 then jsonb_build_object('posting', (select posting_enabled from settings)) else '{}' end);
  if p_step = 5 then
    perform emit('clip.ready', c.source_id, c.id, c.current_version, case when p_result = 'would_send_back'
      then jsonb_build_object('critic', 'would_send_back', 'defects', v_proof -> 'defects') else '{"critic": "pass"}' end);
  end if;
  return jsonb_build_object('result', p_result, 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', p_step);
end $_$;

-- An agent failed twice: the card waits for the admin. The step stays open.
CREATE OR REPLACE FUNCTION cards.fail_card(p_card bigint, p_run bigint, p_reason text) RETURNS void
    LANGUAGE plpgsql
    AS $$
declare c cards;
begin
  c := lock_card(p_card);
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, c.step, 'listener', 'listener', 'stuck', '{"owner": "admin"}', p_reason, p_run);
  update cards set status = 'stuck', stuck_owner = 'admin', stuck_reason = p_reason where id = c.id;  -- keeps redo_limit_hit
  perform emit('needs.admin', c.source_id, c.id, c.current_version, jsonb_build_object('reason', p_reason, 'step', c.step));
end $$;

-- A review that would send the clip back, or that never came, also opens the admin's step.
CREATE OR REPLACE FUNCTION cards.is_passed(p_card bigint, p_version integer, p_step integer) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  select exists (select 1 from cards.punches p
    where p.card_id = p_card and p.version = p_version and p.step = p_step
      and p.result in ('pass', 'sent_anyway', 'would_send_back', 'no_review')
      and not exists (select 1 from cards.reversals v where v.punch_id = p.id))
$$;

-- Makes a card from a moment the Producer picked: the moment and its plan are checked against the video type, then steps 1 and 2
-- are punched together.
CREATE OR REPLACE FUNCTION cards.make_card(s cards.sources, p_brief bigint, p_label text, p_start numeric, p_end numeric, p_point text, p_why text, p_type text, p_plan jsonb, p_time timestamp with time zone, p_replaces bigint, p_actor text, p_via text, p_run bigint) RETURNS jsonb
    LANGUAGE plpgsql
    AS $$
declare v_card bigint; v_id bigint; t video_types; v_plan jsonb := coalesce(p_plan, '{}'); v_by date;
begin
  if p_start is null or p_end is null or p_start < 0 or p_end <= p_start or p_end > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_label, 'label');
  perform need_text(p_point, 'point');
  perform need_text(p_why, 'why it fits the brief');
  if nullif(v_plan ->> 'post_by', '') is not null then           -- ADR-0025
    begin
      v_by := (v_plan ->> 'post_by')::date;
    exception when invalid_datetime_format or datetime_field_overflow then
      perform refuse('bad_proof', '"post_by" is a date, like 2027-01-03');
    end;
    perform need_text(v_plan ->> 'post_by_why', 'post_by_why');
    if v_by < current_date then perform refuse('bad_proof', format('%s has passed, so it can no longer be posted in time', v_by)); end if;
  end if;
  select * into t from video_types where name = p_type;
  if not found then perform refuse('bad_proof', format('There is no video type "%s"', p_type)); end if;
  if t.retired then perform refuse('retired_type', format('"%s" is no longer made', t.name)); end if;
  if t.topic is not null and (not topic_source(t.topic, s.id, p_start, p_end) or exists (
      select 1 from jsonb_array_elements(case when jsonb_typeof(v_plan -> 'stretches') = 'array' then v_plan -> 'stretches' else '[]' end) x
       where x ->> 'use' in ('voice', 'both')
         and not topic_source(t.topic, coalesce((x ->> 'source')::bigint, s.id), (x ->> 'start_s')::numeric, (x ->> 'end_s')::numeric))) then
    perform refuse('topic_source', format('A %s clip needs its voice from %s. Talk about it from anywhere else is not used', t.name,
      (select concat_ws(' or ', case when cardinality(kinds) > 0 then 'footage of ' || array_to_string(kinds, ', ') end,
                        case when voiceover then 'a voiceover they recorded' end,
                        case when cardinality(away_from) > 0 then 'a video without ' || array_to_string(away_from, ', ') || ' in it' end) from topics where name = t.topic)));
  end if;
  if t.opener = 'always' then
    v_plan := v_plan || '{"opener": true, "opener_why": "This type always opens on it"}';
  elsif t.opener = 'subject' then
    v_plan := v_plan || '{"opener": false, "opener_why": "It is the whole clip"}';
  elsif t.opener = 'may' and coalesce((v_plan ->> 'opener')::boolean, false) then
    perform need_text(v_plan ->> 'opener_why', 'opener_why');
  else
    v_plan := v_plan || '{"opener": false}';
  end if;

  insert into cards (source_id, brief_id, label, start_s, end_s, point, step, replaces, type, plan, post_by, post_by_why)
  values (s.id, p_brief, p_label, p_start, p_end, p_point, 3, p_replaces, t.name, v_plan - 'stretches' - 'post_by' - 'post_by_why', v_by,
          case when v_by is not null then v_plan ->> 'post_by_why' end) returning id into v_card;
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

-- The Editor owns the copy, so every redo opens step 3. A copy redo keeps the finished video.
CREATE OR REPLACE FUNCTION cards.open_redo(c cards.cards, p_actor text, p_via text, p_run bigint, p_scope text, p_proof jsonb, p_reason text) RETURNS jsonb
    LANGUAGE plpgsql
    AS $$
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

-- Creates a card: copies the source's Received record into step 1 and punches step 2, together.
-- With p_replaces it also drops the card this one takes over from.
CREATE OR REPLACE FUNCTION cards.pick_moment(p_token text, p_label text, p_start numeric, p_end numeric, p_point text, p_why text, p_type text, p_plan jsonb, p_proposed_time timestamp with time zone DEFAULT NULL::timestamp with time zone, p_replaces bigint DEFAULT NULL::bigint) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; s sources; old cards; v_same bigint; v_said nummultirange; v jsonb;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is not null and r.pass <> 'second_look' then
    perform refuse('wrong_actor', 'Only the Producer''s review picks moments');
  end if;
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
  v_said := said(p_plan -> 'stretches', s.id, p_start, p_end);
  select id into v_same from cards c where c.source_id = s.id and c.id is distinct from p_replaces
     and same_moment(c.start_s, c.end_s, p_start, p_end) and same_words(card_said(c), v_said) order by id limit 1;
  if found then perform refuse('same_moment', format('Card #%s already covers this moment', v_same)); end if;
  select id into v_same from shelf h where h.source_id = s.id and h.kind = 'clip' and h.state <> 'returned'
     and same_moment(h.start_s, h.end_s, p_start, p_end) and same_words(said(null, s.id, h.start_s, h.end_s), v_said) order by id limit 1;
  if found then perform refuse('same_moment', format('This moment is already on the shelf as %s', v_same)); end if;

  v := make_card(s, r.brief_id, p_label, p_start, p_end, p_point, p_why, p_type, p_plan, p_proposed_time, p_replaces,
                 'producer', 'run', r.id);
  if p_replaces is not null then
    perform set_dropped(old, 'producer', 'run', r.id, format('Replaced by card #%s', v ->> 'card'));
  end if;
  return v;
end $$;

-- Hands a video that is only in the library to the Producer.
CREATE OR REPLACE FUNCTION cards.produce(p_source bigint) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform owner_via();
  update sources set producer_done_at = null, producer_note = null, failed_reason = null where id = p_source and kind <> 'broll';
  if not found then perform refuse('bad_run', format('Source %s is not a video the Producer works on', p_source)); end if;
  delete from passes_done where source_id = p_source;          -- the passes start again too (ADR-0016)
  delete from seen where source_id = p_source;
  delete from candidates where source_id = p_source;
  perform emit('source.received', p_source, null, null, '{"asked": true}');
end $$;

-- What the Producer may do with a card that is waiting for it. (To pick a different moment, see pick_moment.)
CREATE OR REPLACE FUNCTION cards.producer_decide(p_token text, p_card bigint, p_choice text, p_reason text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; v_id bigint; v_seen boolean;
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
    -- ADR-0023: a failed check only counts as settled once the admin has watched this version and answered.
    v_seen := c.step = 4 and exists (select 1 from events where card_id = c.id and version = c.current_version and type = 'card.resolved' and payload ->> 'by' = 'admin');
    if not v_seen and (c.step <> 5 or not is_passed(c.id, c.current_version, 4)) then
      perform refuse('checks_failed', 'This version failed the automatic checks. Ask the admin to watch it first, or drop, shelve or replace it');
    end if;
    insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
    values (c.id, c.current_version, 5, 'producer', 'run', 'sent_anyway',
            jsonb_build_object('critic_reason', c.stuck_reason), p_reason, r.id) returning id into v_id;
    update card_versions set critic_not_satisfied = case when not v_seen then c.stuck_reason end where card_id = c.id and version = c.current_version;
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

-- The Producer has finished with a source. Picking nothing is a valid answer, and the note says why.
CREATE OR REPLACE FUNCTION cards.producer_done(p_token text, p_note text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; n int;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer finishes a source'); end if;
  if r.card_id is not null then perform refuse('bad_run', 'This run is about one card, not the whole source'); end if;
  if r.pass is not null then perform refuse('wrong_actor', 'A pass finishes with pass_done'); end if;
  perform need_text(p_note, 'note');
  if exists (select 1 from uncovered(r.source_id)) then
    perform refuse('moments_left', format('Make, set aside or drop every moment you were given first. Left: %s',
                                          (select string_agg(u::text, ', ') from uncovered(r.source_id) u)));
  end if;
  update sources set producer_done_at = clock_timestamp(), producer_note = p_note where id = r.source_id;
  perform emit('source.reviewed', r.source_id, null, null);      -- ADR-0023: the admin gets a summary
  select count(*) into n from cards where source_id = r.source_id;
  return jsonb_build_object('result', 'done', 'source', r.source_id, 'cards', n);
end $$;

CREATE OR REPLACE FUNCTION cards.punch(p_token text, p_card bigint, p_version integer, p_step integer, p_result text, p_scope text DEFAULT NULL::text, p_proof jsonb DEFAULT '{}'::jsonb, p_reason text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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

-- Do two stretches of one video share more than half of the shorter one?
CREATE OR REPLACE FUNCTION cards.same_moment(a1 numeric, a2 numeric, b1 numeric, b2 numeric) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
  select least(a2, b2) - greatest(a1, b1) > 0.5 * least(a2 - a1, b2 - b1)
$$;

-- What is said in a clip (ADR-0017): its stretches with voice in its own video, or without any the whole moment. A clip made of two
-- lines far apart doesn't cover what lies between them.
CREATE OR REPLACE FUNCTION cards.said(p_stretches jsonb, p_source bigint, p_start numeric, p_end numeric) RETURNS nummultirange
    LANGUAGE sql IMMUTABLE
    AS $$
  select coalesce(range_agg(numrange((x ->> 'start_s')::numeric, (x ->> 'end_s')::numeric)), nummultirange(numrange(p_start, p_end)))
    from jsonb_array_elements(case when jsonb_typeof(p_stretches) = 'array' then p_stretches else '[]' end) x
   where x ->> 'use' in ('voice', 'both') and coalesce(x ->> 'source', p_source::text) = p_source::text
     and case when jsonb_typeof(x -> 'start_s') = 'number' and jsonb_typeof(x -> 'end_s') = 'number'
              then (x ->> 'start_s')::numeric < (x ->> 'end_s')::numeric else false end
$$;

CREATE OR REPLACE FUNCTION cards.card_said(c cards.cards) RETURNS nummultirange
    LANGUAGE sql STABLE
    AS $$
  select said((select jsonb_agg(jsonb_build_object('source', x.source_id, 'start_s', x.start_s, 'end_s', x.end_s, 'use', x.use))
                 from card_stretches x where x.card_id = c.id), c.source_id, c.start_s, c.end_s)
$$;

-- Do two clips share more than half of what is said in the shorter one?
CREATE OR REPLACE FUNCTION cards.same_words(a nummultirange, b nummultirange) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    AS $$
  select seconds(a * b) > 0.5 * least(seconds(a), seconds(b))
$$;

CREATE OR REPLACE FUNCTION cards.seconds(a nummultirange) RETURNS numeric
    LANGUAGE sql IMMUTABLE
    AS $$
  select coalesce(sum(upper(x) - lower(x)), 0) from unnest(a) x
$$;

CREATE OR REPLACE FUNCTION cards.set_stuck(c cards.cards, p_step integer, p_actor text, p_via text, p_run bigint, p_owner text, p_reason text, p_proof jsonb, p_limit boolean DEFAULT false) RETURNS bigint
    LANGUAGE plpgsql
    AS $$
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
