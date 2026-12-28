-- Agent runs, jobs, pauses and the model log (ADR-0003, ADR-0006). Applied at every setup (ADR-0012).

CREATE OR REPLACE FUNCTION cards.beat(p_pid integer, p_left jsonb DEFAULT '{}'::jsonb) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  update runs r set expires_at = clock_timestamp() + make_interval(secs => x.value::int + 30)
    from jsonb_each_text(p_left) x where r.id = x.key::bigint and r.ended_at is null;
  update deliveries d set lease_expires_at = clock_timestamp() + make_interval(secs => x.value::int + 60)
    from jsonb_each_text(p_left) x join runs r on r.id = x.key::bigint where d.event_id = r.event_id and d.state = 'leased';
  insert into listener_status (beat_at, pid) values (clock_timestamp(), p_pid)
  on conflict (only_row) do update set beat_at = excluded.beat_at, pid = excluded.pid
$$;

CREATE OR REPLACE FUNCTION cards.chore_ended(p_name text, p_error text DEFAULT NULL::text, p_note text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare n int;
begin
  update chores set ok_at = case when p_error is null then clock_timestamp() else ok_at end, error = p_error,
         failures = case when p_error is null then 0 else failures + 1 end, note = coalesce(p_note, note)
   where name = p_name returning failures into n;
  if n = 3 then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', format('The %s job failed 3 times: %s', p_name, p_error)));
  end if;
end $$;

CREATE OR REPLACE FUNCTION cards.chore_started(p_name text) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  insert into chores (name, started_at) values (p_name, clock_timestamp()) on conflict (name) do update set started_at = excluded.started_at
$$;

CREATE OR REPLACE FUNCTION cards.current_model(p_role text) RETURNS text
    LANGUAGE sql STABLE
    AS $$
  select coalesce((select m.model from cards.role_models m where m.role = p_role order by m.id desc limit 1),
                  (select 'none (code)' from cards.roles r where r.name = p_role and not r.ai))
$$;

CREATE OR REPLACE FUNCTION cards.current_provider(p_role text) RETURNS text
    LANGUAGE sql STABLE
    AS $$
  select m.provider from cards.role_models m where m.role = p_role order by m.id desc limit 1
$$;

CREATE OR REPLACE FUNCTION cards.end_run(p_run bigint, p_status text, p_session text DEFAULT NULL::text, p_cost numeric DEFAULT NULL::numeric, p_log text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  update runs set ended_at = clock_timestamp(), exit_status = p_status, session_id = p_session, cost_usd = p_cost,
         log_path = p_log where id = p_run and ended_at is null;
  if not found then perform refuse('bad_run', 'That run is not active'); end if;
end $$;

-- Ends a run and settles its event: done, try once more, or hand it to the admin. Safe to call twice.
--   p_status: ok, crashed, timeout, or interrupted (the listener stopped; that is not the agent's failure)
CREATE OR REPLACE FUNCTION cards.finish_job(p_run bigint, p_status text, p_detail text DEFAULT NULL::text, p_log text DEFAULT NULL::text, p_report jsonb DEFAULT '{}'::jsonb) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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

  -- A pass that said it was done hands the same event to what comes next (ADR-0016).
  if r.agent = 'producer' and r.pass in ('picture', 'words', 'match') and p_status = 'ok'
     and exists (select 1 from passes_done where source_id = r.source_id and pass = r.pass and run_id = r.id) then
    update deliveries set state = 'pending', attempts = 0, lease_expires_at = null, last_error = null
     where event_id = r.event_id and consumer = 'agents';
    return 'next';
  end if;

  -- The platform is chosen, so the same event goes to the Editor. If it couldn't be chosen in two tries the clip is made without: a choice
  -- that makes a clip better must never be what stops it (ADR-0021).
  if r.agent = 'strategist' and r.pass = 'platform' and p_status <> 'paused' then
    if c.plan ? 'made_for' or not platform_open(c) then
      update deliveries set state = 'pending', attempts = 0, lease_expires_at = null, last_error = null
       where event_id = r.event_id and consumer = 'agents';
      return 'next';
    end if;
    update deliveries set state = 'pending', lease_expires_at = null, last_error = coalesce(p_detail, 'no platform was chosen')
     where event_id = r.event_id and consumer = 'agents';
    return 'retry';
  end if;

  -- A Producer that picked something and exited cleanly has finished with the source, unless a moment it was given is left.
  if r.agent = 'producer' and r.pass is null and r.card_id is null and p_status = 'ok'
     and (exists (select 1 from punches where run_id = r.id) or exists (select 1 from shelf where run_id = r.id))
     and not exists (select 1 from uncovered(r.source_id)) then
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

  v_reason := coalesce(p_detail, case p_status when 'ok' then 'it ended without recording an answer'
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
  v_name := case when r.pass = 'second_look' or r.agent = 'second_look' then 'The second look'
                 when r.pass is not null then format('The Producer''s %s pass', r.pass)
                 when r.agent = 'trial' then 'The trial of a skill change'
                 when r.agent = 'checks' then 'The automatic checks' else 'The ' || initcap(r.agent) end;
  v_reason := format('%s failed twice: %s', v_name, v_reason);
  if r.pass = 'second_look' then
    update shelf set look = 'failed', look_note = v_reason
     where id = (select (payload ->> 'shelf')::bigint from events where id = r.event_id);
  elsif r.agent = 'trial' then
    update proposals set state = 'failed', trial = jsonb_build_object('failed', v_reason)
     where id = (select (payload ->> 'proposal')::bigint from events where id = r.event_id) and state = 'trying';
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', v_reason));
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

-- What a run starts with: its brief, its video and its cards, with what kind of video each stretch is from. Retired video types are
-- left out.
CREATE OR REPLACE FUNCTION cards.job_context(p_token text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; v jsonb;
begin
  r := run_for(p_token);
  if r.agent = 'trial' then
    return trial_context(p_token) || jsonb_build_object('agent', r.agent);
  end if;
  if r.pass = 'platform' then                                   -- ADR-0021: one clip, and how earlier ones were divided and did
    return (select jsonb_build_object('agent', r.agent, 'pass', r.pass, 'model', r.model, 'provider', r.provider, 'brief', to_jsonb(b) - 'created_at',
        'source', to_jsonb(s), 'cards', jsonb_build_array(to_jsonb(c) || jsonb_build_object('version', r.version)),
        'timing', posts_a_week_on(),
        'made_for', (select coalesce(jsonb_agg(x.plan ->> 'made_for' order by x.id desc), '[]') from (
           select k.id, k.plan from cards k where k.plan ? 'made_for' and k.status <> 'dropped' and k.id <> c.id order by k.id desc limit 28) x))
      from cards c, sources s, briefs b where c.id = r.card_id and s.id = c.source_id and b.id = r.brief_id);
  end if;
  if r.agent = 'strategist' then                                -- ADR-0015: the waiting feedback, its clips and the latest proposals
    return jsonb_build_object('agent', r.agent, 'model', r.model, 'provider', r.provider,
      'timing', posts_a_week_on(),
      'feedback', (select coalesce(jsonb_agg(jsonb_build_object('id', f.id, 'kind', f.kind, 'words', f.words, 'card', f.card_id,
                     'version', f.version, 'proposal', f.proposal_id, 'at', f.created_at) order by f.id), '[]') from feedback f where f.run_id is null),
      'cards', (select coalesce(jsonb_agg(jsonb_build_object('card', c.id, 'label', c.label, 'type', c.type, 'status', c.status,
                  'versions', (select jsonb_agg(jsonb_build_object('version', v.version, 'clip_path', v.clip_path, 'redo_scope', v.redo_scope,
                                 'copy', v.copy) order by v.version) from card_versions v where v.card_id = c.id),
                  'punches', (select jsonb_agg(jsonb_build_object('version', k.version, 'step', k.step, 'actor', k.actor, 'result', k.result,
                                 'scope', k.scope, 'reason', k.reason, 'proof', k.proof) order by k.id) from punches k where k.card_id = c.id))
                  order by c.id), '[]')
                  from cards c where c.id in (select card_id from feedback where run_id is null)),
      'proposals', (select coalesce(jsonb_agg(jsonb_build_object('id', p.id, 'skill', p.skill, 'old', p.old_text, 'new', p.new_text, 'why', p.why,
                      'state', p.state, 'trial', p.trial, 'replies', (select jsonb_agg(f.words) from feedback f where f.proposal_id = p.id))
                      order by p.id desc), '[]') from (select * from proposals order by id desc limit 10) p));
  end if;
  select jsonb_build_object('agent', r.agent, 'pass', r.pass, 'model', r.model, 'provider', r.provider, 'brief', to_jsonb(b) - 'created_at',
           'source', case when r.agent <> 'critic' then to_jsonb(s) end,
           'cards', (select coalesce(jsonb_agg(
              case when r.agent = 'critic' then
                jsonb_build_object('card', c.id, 'version', cv.version, 'clip_path', cv.clip_path, 'copy', cv.copy, 'label', c.label, 'point', c.point)
              else
                to_jsonb(c) || jsonb_build_object('version', to_jsonb(cv), 'last_redo', (
                  select jsonb_build_object('by', p.actor, 'scope', p.scope, 'reason', p.reason, 'rules', p.proof ? 'rules') from punches p
                   where p.card_id = c.id and p.result = 'redo' order by p.id desc limit 1),
                  'stretches', (select coalesce(jsonb_agg(to_jsonb(x) || jsonb_build_object('path', xs.path, 'content_hash', xs.content_hash, 'origin', xs.origin, 'source_kind', xs.kind,
                      'filmed_at', xs.filmed_at) order by x.n), '[]')
                    from card_stretches x join sources xs on xs.id = x.source_id where x.card_id = c.id),
                  'answers', (select jsonb_agg(jsonb_build_object('question', q.question, 'answer', q.answer) order by q.id)
                    from questions q where q.card_id = c.id and q.answer is not null))
              end order by c.id), '[]')
             from cards c join card_versions cv on cv.card_id = c.id
              and cv.version = case when r.agent = 'producer' then c.current_version else r.version end
            where c.source_id = r.source_id and (r.agent = 'producer' or c.id = r.card_id)))
    into v from briefs b, sources s where b.id = r.brief_id and s.id = r.source_id;
  if r.agent = 'critic' then                                    -- ADR-0019: for the look for the same lesson, never for the verdict
    v := v || jsonb_build_object('recent', (select coalesce(jsonb_agg(to_jsonb(x) order by x."on" desc), '[]') from (
      select 'posted' state, max(p.posted_at) "on", concat_ws(': ', p.title, left(p.caption, 300)) about from published p
       where p.posted_at > now() - interval '1 year' and p.card_id is distinct from r.card_id group by 3
      union all
      select 'planned', (select (k.proof ->> 'post_time')::timestamptz from punches k where k.card_id = c.id and k.version = c.current_version and k.step = 6
                          and k.result = 'pass' order by k.id desc limit 1), concat_ws(': ', c.label, c.point)
        from cards c where c.status in ('open', 'stuck') and c.step = 7 and c.id <> r.card_id) x where x."on" is not null));
  end if;
  if r.agent = 'producer' and r.card_id is not null then        -- ADR-0023: what the admin said after watching this version
    v := v || jsonb_build_object('admin_said', (select e.payload ->> 'note' from events e where e.card_id = r.card_id and e.type = 'card.resolved'
      and e.version = r.version and e.payload ->> 'by' = 'admin' order by e.id desc limit 1));
  end if;
  if r.agent = 'producer' then
    v := v || jsonb_build_object('types', (select jsonb_agg(to_jsonb(t)) from video_types t where not t.retired),
      'shelf', (select coalesce(jsonb_agg(to_jsonb(h) - 'run_id'), '[]') from shelf h where h.source_id = r.source_id),
      'posted', (select coalesce(jsonb_agg(jsonb_build_object('platform', p.platform, 'title', p.title, 'caption', left(p.caption, 300),
                   'lesson', p.lesson, 'on', p.posted_at::date) order by p.posted_at desc), '[]') from published p));
  end if;
  if r.agent = 'producer' then                                  -- ADR-0016: what the passes before this one saved
    v := v || jsonb_build_object(
      'seen', (select coalesce(jsonb_agg(to_jsonb(x) - 'run_id' - 'source_id' order by x.start_s), '[]') from seen x where x.source_id = r.source_id),
      'moments', (select coalesce(jsonb_agg(to_jsonb(m) - 'run_id' - 'source_id'
                    || jsonb_build_object('left', m.id in (select uncovered(r.source_id))) order by m.id), '[]')
                    from candidates m where m.source_id = r.source_id),
      'passes', (select coalesce(jsonb_object_agg(d.pass, d.note), '{}') from passes_done d where d.source_id = r.source_id));
  elsif r.agent = 'editor' then                                -- what is seen around the moment
    v := v || jsonb_build_object('known_people', (select coalesce(jsonb_agg(distinct t.who), '[]') from tags t join cards k on k.source_id = t.source_id where k.id = r.card_id));
    v := v || jsonb_build_object('seen', (select coalesce(jsonb_agg(to_jsonb(x) - 'run_id' order by x.source_id, x.start_s), '[]')
      from seen x join cards k on k.id = r.card_id
     where (x.source_id = k.source_id and x.end_s > k.start_s - 300 and x.start_s < k.end_s + 300)
        or exists (select 1 from card_stretches y where y.card_id = k.id and y.source_id = x.source_id
                     and x.end_s > y.start_s - 30 and x.start_s < y.end_s + 30)),
      'topics_free', (select coalesce(jsonb_agg(jsonb_build_object('source', s.id, 'topic', t.name)), '[]') from topics t, sources s
         where (s.id = (select source_id from cards where id = r.card_id) or s.id in (select source_id from card_stretches where card_id = r.card_id))
           and topic_free(t.name, s.id)));
  end if;
  if r.pass = 'second_look' then
    v := v || jsonb_build_object('shelved', (select to_jsonb(h) - 'run_id' from shelf h join events e on h.id = (e.payload ->> 'shelf')::bigint
                                              where e.id = r.event_id));
  end if;
  return v;
end $$;

-- Which role, if any, an event is for, at which step, and in which of its passes. A second look is a Producer pass (ADR-0010).
CREATE OR REPLACE FUNCTION cards.job_for(p_event bigint, p_agents jsonb DEFAULT NULL::jsonb) RETURNS TABLE(agent text, step integer, pass text)
    LANGUAGE plpgsql STABLE
    AS $$
declare e events; c cards; v_pass text;
        v_types constant text[] := array['card.created', 'clip.edited', 'clip.checked', 'clip.approved', 'redo.requested', 'copy.revised',
                                         'redo.limit_reached', 'card.stuck', 'card.resolved', 'decision.undone', 'post.retry'];
begin
  select * into e from events where id = p_event;
  if e.type = 'source.received' then
    if exists (select 1 from sources s where s.id = e.source_id and s.producer_done_at is null and s.failed_reason is null)
       and not exists (select 1 from events x where x.source_id = e.source_id and x.type = e.type and x.id > e.id) then
      -- ADR-0016: the passes that are on and not done yet come first, in order. Without p_agents: whether there is work at all.
      foreach v_pass in array array['picture', 'words', 'match'] loop
        if (p_agents is null or p_agents ? ('producer.' || v_pass))
           and not exists (select 1 from passes_done d where d.source_id = e.source_id and d.pass = v_pass)
           and (v_pass <> 'match' or exists (select 1 from candidates m where m.source_id = e.source_id)) then
          return query select 'producer', 2, v_pass;
          return;
        end if;
      end loop;
      return query select 'producer', 2, null::text;
    end if;
    return;
  end if;
  if e.type = 'shelf.second_look' then
    if exists (select 1 from shelf h where h.id = (e.payload ->> 'shelf')::bigint and h.look = 'waiting' and h.state = 'shelved') then
      return query select 'producer', null::int, 'second_look';
    end if;
    return;
  end if;
  if e.type = 'feedback.received' then                       -- one Strategist run takes all that waits; one proposal at a time
    if exists (select 1 from feedback where run_id is null)
       and not exists (select 1 from events x where x.type = e.type and x.id > e.id)
       and not exists (select 1 from proposals where state in ('trying', 'tried')) then
      return query select 'strategist', null::int, null::text;
    end if;
    return;
  end if;
  if e.type = 'proposal.made' then
    if exists (select 1 from proposals p where p.id = (e.payload ->> 'proposal')::bigint and p.state = 'trying') then
      return query select 'trial', null::int, null::text;
    end if;
    return;
  end if;
  if e.type <> all (v_types) then return; end if;
  -- Only the newest of a card's events counts.
  if exists (select 1 from events x where x.card_id = e.card_id and x.id > e.id and x.type = any (v_types)) then return; end if;
  select * into c from cards where id = e.card_id;
  if c.status = 'stuck' and c.stuck_owner = 'producer' then
    return query select 'producer', c.step, null::text;
  elsif c.status = 'open' and c.step = 7 and not (select posting_enabled from settings) and exists (
      select 1 from dry_runs d where d.card_id = c.id and d.version = c.current_version and d.created_at > (
        select max(p.created_at) from punches p where p.card_id = c.id and p.version = c.current_version and p.step = 6 and p.result = 'pass')) then
    return;                                                  -- ADR-0018: its dry run is made, and that is all while posting is off
  elsif c.status = 'open' and c.step = 7 and (select posting_enabled from settings) and e.type = 'clip.approved'
        and not e.payload ? 'sent_by' and not coalesce((e.payload ->> 'posting')::boolean, false) then
    return;                                                  -- ADR-0020: approved while posting was off, so the admin sends it by hand
  elsif c.status = 'open' and c.step = 7 and (select posting_enabled from settings) and not (
      e.type in ('post.retry', 'card.resolved') and exists (   -- ADR-0030: a failed post again, once for each time the admin asks
        select 1 from posts o where o.card_id = c.id and o.state = 'failed' and o.updated_at < e.created_at)) and not exists (
      select 1 from punches p, jsonb_array_elements_text(p.proof -> 'platforms') x where p.id = (
        select max(q.id) from punches q where q.card_id = c.id and q.version = c.current_version and q.step = 6 and q.result = 'pass')
        and not exists (select 1 from posts o where o.card_id = c.id and o.platform = x)) then
    return;                                                  -- ADR-0020: every platform was tried; what is left is seeing them live
  elsif p_agents ? 'strategist.platform' and platform_open(c) then
    return query select 'strategist', 3, 'platform'::text;    -- ADR-0021: before the Editor starts
  elsif c.status = 'open' and c.step in (3, 4, 5, 7) then
    return query select s.actor, s.step, null::text from steps s where s.step = c.step;
  end if;
end $$;

-- An agent's call is tied to its own run by its token; the listener's jobs (the labeler) name their role and source.
CREATE OR REPLACE FUNCTION cards.log_inference(p_token text, p jsonb) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; v_id bigint;
begin
  if session_user = 'cards_agent' then
    r := run_for(p_token);
  elsif session_user <> 'cards_listener' then
    perform refuse('not_allowed', 'Only agents and the listener record model calls');
  elsif coalesce(p ->> 'role', '') = '' then
    perform refuse('bad_proof', 'A model call from the listener''s jobs needs "role"');
  end if;
  if coalesce(p ->> 'model_asked', '') = '' or coalesce(p ->> 'ended', '') = '' then
    perform refuse('bad_proof', 'A model call needs "model_asked" and "ended"');
  end if;
  insert into inference (role, run_id, source_id, card_id, version, model_asked, model_used, input_tokens, output_tokens,
                         cache_read_tokens, cache_write_tokens, cost_usd, turns, session_id, transcript, ended, provider)
  values (coalesce(r.agent, p ->> 'role'), r.id, coalesce(r.source_id, (p ->> 'source')::bigint), r.card_id, r.version,
          p ->> 'model_asked', p ->> 'model_used', (p ->> 'input_tokens')::bigint, (p ->> 'output_tokens')::bigint,
          (p ->> 'cache_read_tokens')::bigint, (p ->> 'cache_write_tokens')::bigint, (p ->> 'cost_usd')::numeric,
          (p ->> 'turns')::int, p ->> 'session_id', p ->> 'transcript', p ->> 'ended', coalesce(r.provider, p ->> 'provider'))
  returning id into v_id;
  return v_id;
end $$;

-- What a run is allowed to see. The Critic never gets the Editor's notes or earlier verdicts.
CREATE OR REPLACE FUNCTION cards.my_job(p_token text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs;
begin
  r := run_for(p_token);
  return job_context(p_token) || jsonb_build_object('job',
    jsonb_build_object('run', r.id, 'card', r.card_id, 'version', r.version, 'step', r.step));
end $$;

CREATE OR REPLACE FUNCTION cards.note_skills(p_run bigint, p_skills text) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$ update runs set skills = p_skills where id = p_run $$;

-- Something outside the agents' control stopped work. One row per cause; telling the admin once is enough.
CREATE OR REPLACE FUNCTION cards.pause_work(p_kind text, p_reason text, p_model text DEFAULT NULL::text, p_retry timestamp with time zone DEFAULT NULL::timestamp with time zone) RETURNS timestamp with time zone
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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

-- A listener that has just started owns every run left open by the one before it.
CREATE OR REPLACE FUNCTION cards.recover() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_run bigint; n int := 0;
begin
  for v_run in select id from runs where event_id is not null and ended_at is null order by id loop
    perform finish_job(v_run, 'interrupted');
    n := n + 1;
  end loop;
  return n;
end $$;

CREATE OR REPLACE FUNCTION cards.resume_now() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform owner_via();
  return resume_work(array['usage_limit', 'signed_out', 'outage', 'model', 'disk']);
end $$;

CREATE OR REPLACE FUNCTION cards.resume_work(p_kinds text[], p_model text DEFAULT NULL::text) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare p pauses; n int := 0;
begin
  for p in update pauses set ended_at = clock_timestamp() where ended_at is null and kind = any (p_kinds)
             and (kind <> 'model' or p_model is null or model = p_model) returning * loop
    perform emit('work.resumed', null, null, null, jsonb_build_object('kind', p.kind));
    n := n + 1;
  end loop;
  return n;
end $$;

-- Which of these runs are working on something that was dropped or shelved meanwhile?
CREATE OR REPLACE FUNCTION cards.runs_to_stop(p_runs bigint[]) RETURNS SETOF bigint
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  select r.id from runs r join cards c on c.id = r.card_id
   where r.id = any (p_runs) and r.ended_at is null and c.status in ('dropped', 'shelved')
  union all
  select r.id from runs r join events e on e.id = r.event_id join shelf h on h.id = (e.payload ->> 'shelf')::bigint
   where r.id = any (p_runs) and r.ended_at is null and r.pass = 'second_look' and h.look <> 'waiting' and h.look_note = 'The admin brought it back'
$$;

CREATE OR REPLACE FUNCTION cards.runs_today() RETURNS integer
    LANGUAGE sql STABLE
    AS $$
  select count(*)::int from cards.runs r join cards.roles o on o.name = r.agent where o.ai and r.started_at >= current_date
     and r.event_id is not null and coalesce(r.exit_status, '') not in ('paused', 'interrupted')
$$;

CREATE OR REPLACE FUNCTION cards.set_model(p_role text, p_model text, p_provider text DEFAULT 'claude_code') RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_via text;
begin
  v_via := owner_via();
  if not exists (select 1 from roles where name = p_role and ai and not retired) then
    perform refuse('no_such_role', format('"%s" is not a role that uses a model', p_role));
  end if;
  perform need_text(p_model, 'model');
  perform need_text(p_provider, 'provider');
  insert into role_models (role, model, provider, set_by) values (p_role, p_model, p_provider, 'admin, ' || v_via);
end $$;

-- Gives the listener its next job, recording the model and provider on the run (ADR-0013). Paused roles and the daily cap are kept
-- to; while something is paused, one run tries again after retry_at and the rest wait for it (ADR-0006).
CREATE OR REPLACE FUNCTION cards.start_next_job(p_agents jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare
  d deliveries; e events; c cards; j record; o roles; v_run bigint; v_token text; v_brief bigint; v_secs int; v_old bigint;
  v_event bigint; v_model text; v_key text;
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
    select * into j from job_for(d.event_id, p_agents);
    if not found then
      update deliveries set state = 'done' where event_id = d.event_id and consumer = 'agents';
      continue;
    end if;
    v_key := j.agent || coalesce('.' || j.pass, '');          -- a pass is switched on by itself: producer.second_look
    if not p_agents ? v_key then continue; end if;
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

    v_secs := (p_agents ->> v_key)::int;
    v_token := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
    insert into runs (agent, pass, source_id, card_id, version, brief_id, event_id, step, model, provider, token_hash, expires_at)
    values (j.agent, j.pass, e.source_id, e.card_id, case when e.card_id is not null then c.current_version end, v_brief, e.id, j.step, v_model,
            current_provider(j.agent),
            encode(sha256(convert_to(v_token, 'UTF8')), 'hex'), clock_timestamp() + make_interval(secs => v_secs + 30))
    returning id into v_run;
    update deliveries set state = 'leased', attempts = attempts + 1,
           lease_expires_at = clock_timestamp() + make_interval(secs => v_secs + 60)
     where event_id = d.event_id and consumer = 'agents';
    return jsonb_build_object('run', v_run, 'token', v_token, 'agent', j.agent, 'pass', j.pass, 'seconds', v_secs, 'event', e.id, 'model', v_model, 'provider', current_provider(j.agent),
      'source', e.source_id, 'card', e.card_id, 'version', case when e.card_id is not null then c.current_version end,
      'step', j.step, 'attempt', d.attempts + 1);
  end loop;
  return null;
end $$;

CREATE OR REPLACE FUNCTION cards.start_run(p_agent text, p_source bigint, p_card bigint DEFAULT NULL::bigint, p_version integer DEFAULT NULL::integer, p_seconds integer DEFAULT 1800) RETURNS TABLE(run_id bigint, token text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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

-- Anything holding up work that belongs to no card. The same words are not repeated within a day.
CREATE OR REPLACE FUNCTION cards.tell_admin(p_reason text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  if not exists (select 1 from events where type = 'needs.admin' and card_id is null and payload ->> 'reason' = p_reason
                   and created_at > clock_timestamp() - interval '1 day') then
    perform emit('needs.admin', null, null, null, jsonb_build_object('reason', p_reason));
  end if;
end $$;
