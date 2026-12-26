-- A redo counts as changed when the video, the copy or the edit plan differs. The plan matters because the checks read it too: a set
-- listed by mistake can be fixed without changing a single frame (card 9, 2026-12-25). Versions made before this have no plan hash,
-- so they never count as the same plan.
set local role cards_owner;
set local search_path = cards;

alter table card_versions add column edit_sha256 text check (edit_sha256 ~ '^[0-9a-f]{64}$');
alter table card_versions drop constraint card_versions_card_id_video_sha256_copy_hash_key;
alter table card_versions add unique (card_id, video_sha256, copy_hash, edit_sha256);

drop function check_not_repeat(bigint, int, text, text);
create function check_not_repeat(p_card bigint, p_version int, p_sha text, p_copy_hash text, p_edit text) returns void
language plpgsql as $$
declare v int;
begin
  select version into v from card_versions
   where card_id = p_card and version <> p_version and video_sha256 = p_sha and copy_hash = p_copy_hash and edit_sha256 = p_edit limit 1;
  if found then
    perform refuse('unchanged', format('The video, copy and edit plan are all the same as v%s of this card', v));
  end if;
end $$;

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
end $$;
