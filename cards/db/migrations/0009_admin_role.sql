-- The person who decides is the admin, whoever the creator is. A database made before this had its own name for that login
-- and for the actor it records. That name is read from the login itself, history is moved over to "admin" and keeps its meaning.
-- A new database already says "admin" everywhere, so for it only the functions and the view below are written again.
do $$
declare v_old text[]; o text;
begin
  select array_agg(substr(rolname, 7)) into v_old from pg_roles
   where rolname like 'cards\_%' and rolcanlogin
     and rolname not in ('cards_agent', 'cards_listener', 'cards_telegram', 'cards_publisher', 'cards_admin');
  if v_old is null then return; end if;
  if cardinality(v_old) > 1 then raise exception 'More than one login could be the admin: %', v_old; end if;
  o := v_old[1];
  execute format('alter role %I rename to cards_admin', 'cards_' || o);

  alter table cards.cards drop constraint cards_stuck_owner_check;
  update cards.cards set stuck_owner = 'admin' where stuck_owner = o;
  alter table cards.cards add constraint cards_stuck_owner_check check (stuck_owner in ('admin', 'producer', 'system'));
  update cards.steps set actor = 'admin' where actor = o;
  update cards.questions set answered_by = 'admin' where answered_by = o;
  update cards.shelf set look_note = 'The admin brought it back' where look_note = initcap(o) || ' brought it back';
  update cards.role_models set set_by = 'admin, ' || substr(set_by, length(o) + 3) where set_by like o || ', %';

  -- Append-only tables: renaming the actor is not a change to what happened, so their guard is lifted for these updates only.
  alter table cards.punches disable trigger append_only;
  update cards.punches set actor = 'admin' where actor = o;
  update cards.punches set proof = jsonb_set(proof, '{owner}', '"admin"') where proof ->> 'owner' = o;
  alter table cards.punches enable trigger append_only;
  alter table cards.reversals disable trigger append_only;
  update cards.reversals set actor = 'admin' where actor = o;
  alter table cards.reversals enable trigger append_only;
  alter table cards.events drop constraint events_type_check;
  alter table cards.events disable trigger append_only;
  update cards.events set type = 'needs.admin' where type = 'needs.' || o;
  update cards.events set payload = jsonb_set(payload, '{by}', '"admin"') where payload ->> 'by' = o;
  alter table cards.events enable trigger append_only;
  alter table cards.events add constraint events_type_check check (type in ('source.received', 'card.created', 'clip.edited', 'clip.checked',
    'clip.reviewed', 'redo.requested', 'redo.limit_reached', 'clip.ready', 'clip.approved', 'clip.held', 'clip.dropped', 'decision.undone',
    'clip.posted', 'needs.admin', 'card.resolved', 'run.failed', 'brief.saved', 'copy.revised', 'card.stuck', 'source.added', 'clip.shelved',
    'shelf.second_look', 'shelf.returned', 'work.paused', 'work.resumed', 'cap.reached', 'checkin.needed', 'post.retry'));
  execute format('alter function cards.%I(text) rename to tell_admin', 'tell_' || o);
end $$;

set local role cards_owner;
set local search_path = cards;

CREATE OR REPLACE FUNCTION cards.ask(p_token text, p_card bigint, p_version integer, p_question text, p_at_s numeric DEFAULT NULL::numeric)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.bring_back(p_shelf bigint, p_note text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare h shelf; v_via text;
begin
  v_via := owner_via();
  select * into h from shelf where id = p_shelf for update;
  if not found then perform refuse('no_such_card', format('There is nothing on the shelf with number %s', p_shelf)); end if;
  perform need_text(p_note, 'note');
  if h.look = 'waiting' then update shelf set look = 'agreed', look_note = 'The admin brought it back' where id = h.id; end if;
  return from_shelf(h, (select max(id) from briefs), p_note, null, null, null, 'admin', v_via, null);
end $function$;

CREATE OR REPLACE FUNCTION cards.chore_ended(p_name text, p_error text DEFAULT NULL::text, p_note text DEFAULT NULL::text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare n int;
begin
  update chores set ok_at = case when p_error is null then clock_timestamp() else ok_at end, error = p_error,
         failures = case when p_error is null then 0 else failures + 1 end, note = coalesce(p_note, note)
   where name = p_name returning failures into n;
  if n = 3 then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', format('The %s job failed 3 times: %s', p_name, p_error)));
  end if;
end $function$;

CREATE OR REPLACE FUNCTION cards.decide(p_card bigint, p_version integer, p_result text, p_scope text DEFAULT NULL::text, p_proof jsonb DEFAULT '{}'::jsonb, p_reason text DEFAULT NULL::text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.do_punch(c cards, p_version integer, p_step integer, p_actor text, p_via text, p_run bigint, p_result text, p_scope text, p_proof jsonb, p_reason text)
 RETURNS jsonb
 LANGUAGE plpgsql
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.fail_card(p_card bigint, p_run bigint, p_reason text)
 RETURNS void
 LANGUAGE plpgsql
AS $function$
declare c cards;
begin
  c := lock_card(p_card);
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, c.step, 'listener', 'listener', 'stuck', '{"owner": "admin"}', p_reason, p_run);
  update cards set status = 'stuck', stuck_owner = 'admin', stuck_reason = p_reason where id = c.id;  -- keeps redo_limit_hit
  perform emit('needs.admin', c.source_id, c.id, c.current_version, jsonb_build_object('reason', p_reason, 'step', c.step));
end $function$;

CREATE OR REPLACE FUNCTION cards.finish_job(p_run bigint, p_status text, p_detail text DEFAULT NULL::text, p_log text DEFAULT NULL::text, p_report jsonb DEFAULT '{}'::jsonb)
 RETURNS text
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.label_failed(p_source bigint, p_name text, p_reason text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare n int;
begin
  update sources set label_tries = label_tries + 1 where id = p_source returning label_tries into n;
  if n = 3 then perform tell_admin(format('%s could not be labelled: %s', p_name, p_reason)); end if;
end $function$;

CREATE OR REPLACE FUNCTION cards.owner_via()
 RETURNS text
 LANGUAGE plpgsql
 STABLE
AS $function$
begin
  if session_user = 'cards_admin' then return 'cli'; end if;
  if session_user = 'cards_telegram' then return 'telegram'; end if;
  perform refuse('not_admin', 'Only the admin can do this');
end $function$;

CREATE OR REPLACE FUNCTION cards.producer_decide(p_token text, p_card bigint, p_choice text, p_reason text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.punch(p_token text, p_card bigint, p_version integer, p_step integer, p_result text, p_scope text DEFAULT NULL::text, p_proof jsonb DEFAULT '{}'::jsonb, p_reason text DEFAULT NULL::text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare r runs; c cards;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if p_result = 'drop' then
    perform refuse('bad_result', 'Only the admin drops a card directly. The Producer drops one that is waiting for its decision');
  end if;
  return do_punch(c, p_version, p_step, r.agent, 'run', r.id, p_result, p_scope, p_proof, p_reason);
end $function$;

CREATE OR REPLACE FUNCTION cards.resolve(p_card bigint, p_note text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare c cards; v_via text; v_reason text;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if c.status <> 'stuck' then perform refuse('not_stuck', format('Card #%s is not stuck', c.id)); end if;
  perform need_text(p_note, 'answer or note');
  if c.redo_limit_hit and c.stuck_owner = 'producer' then
    perform refuse('not_waiting', 'The Producer decides this one. You can drop it instead');
  end if;
  update questions set answer = p_note, answered_by = 'admin', answered_at = clock_timestamp()
   where card_id = c.id and answer is null;
  if c.redo_limit_hit then
    select reason into v_reason from punches where card_id = c.id and version = c.current_version and result = 'stuck'
       and proof ? 'wanted_scope' order by id desc limit 1;
    update cards set stuck_owner = 'producer', stuck_reason = v_reason where id = c.id;
  else
    update cards set status = 'open', stuck_owner = null, stuck_reason = null where id = c.id;
  end if;
  perform emit('card.resolved', c.source_id, c.id, c.current_version,
               jsonb_build_object('step', c.step, 'by', 'admin', 'via', v_via, 'note', p_note));
  return jsonb_build_object('result', 'resolved', 'card', c.id, 'version', c.current_version, 'step', c.step);
end $function$;

CREATE OR REPLACE FUNCTION cards.runs_to_stop(p_runs bigint[])
 RETURNS SETOF bigint
 LANGUAGE sql
 STABLE SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
  select r.id from runs r join cards c on c.id = r.card_id
   where r.id = any (p_runs) and r.ended_at is null and c.status in ('dropped', 'shelved')
  union all
  select r.id from runs r join events e on e.id = r.event_id join shelf h on h.id = (e.payload ->> 'shelf')::bigint
   where r.id = any (p_runs) and r.ended_at is null and r.agent = 'second_look' and h.look <> 'waiting' and h.look_note = 'The admin brought it back'
$function$;

CREATE OR REPLACE FUNCTION cards.set_model(p_role text, p_model text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
declare v_via text;
begin
  v_via := owner_via();
  if not exists (select 1 from roles where name = p_role and ai) then
    perform refuse('no_such_role', format('"%s" is not a role that uses a model', p_role));
  end if;
  perform need_text(p_model, 'model');
  insert into role_models (role, model, set_by) values (p_role, p_model, 'admin, ' || v_via);
end $function$;

CREATE OR REPLACE FUNCTION cards.set_stuck(c cards, p_step integer, p_actor text, p_via text, p_run bigint, p_owner text, p_reason text, p_proof jsonb, p_limit boolean DEFAULT false)
 RETURNS bigint
 LANGUAGE plpgsql
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.shelve_unanswered()
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

CREATE OR REPLACE FUNCTION cards.tell_admin(p_reason text)
 RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
begin
  if not exists (select 1 from events where type = 'needs.admin' and card_id is null and payload ->> 'reason' = p_reason
                   and created_at > clock_timestamp() - interval '1 day') then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', p_reason));
  end if;
end $function$;

CREATE OR REPLACE FUNCTION cards.undo(p_card bigint, p_reason text DEFAULT NULL::text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'cards', 'pg_temp'
AS $function$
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
end $function$;

drop view verdicts;
create view verdicts as
 SELECT p.card_id,
    p.version,
    p.result AS critic,
    p.reason AS critic_reason,
    d.result AS admin,
    d.reason AS admin_reason,
    ((p.result = 'pass'::text) = (d.result = 'pass'::text)) AS agree,
    d.created_at AS decided_at
   FROM (punches p
     JOIN LATERAL ( SELECT x.result,
            x.reason,
            x.created_at
           FROM punches x
          WHERE ((x.card_id = p.card_id) AND (x.version = p.version) AND (x.step = 6) AND (x.actor = 'admin'::text) AND (x.result = ANY (ARRAY['pass'::text, 'redo'::text, 'drop'::text])) AND (NOT (EXISTS ( SELECT 1
                   FROM reversals v
                  WHERE (v.punch_id = x.id)))))
          ORDER BY x.id DESC
         LIMIT 1) d ON (true))
  WHERE ((p.step = 5) AND (p.actor = 'critic'::text) AND (p.result = ANY (ARRAY['pass'::text, 'would_send_back'::text])));
grant select on verdicts to cards_listener, cards_telegram, cards_publisher, cards_admin;
