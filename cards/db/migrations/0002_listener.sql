-- The queue behind the listener. Claiming an event and starting its run is one transaction, so two workers can never
-- start the same job, and an event that arrives twice finds nothing left to do.

set local role cards_owner;
set local search_path = cards;

create table consumers (name text primary key);
insert into consumers values ('agents');                 -- Telegram joins in its own phase

alter table runs add column event_id bigint references events, add column step int references steps;
create index on runs (event_id);
create index on deliveries (consumer, state, event_id);
create index on events (card_id, id);

alter table sources add column producer_done_at timestamptz, add column producer_note text,
                    add column failed_reason text;       -- the Producer failed twice; waiting for the admin

create table listener_status (
  only_row boolean primary key default true check (only_row),
  beat_at  timestamptz not null,
  pid      int not null
);

insert into deliveries (event_id, consumer) select id, 'agents' from events;

create or replace function emit(p_type text, p_source bigint, p_card bigint, p_version int, p_payload jsonb default '{}')
returns bigint language plpgsql as $$
declare v_id bigint;
begin
  insert into events (type, source_id, card_id, version, payload)
  values (p_type, p_source, p_card, p_version, coalesce(p_payload, '{}')) returning id into v_id;
  insert into deliveries (event_id, consumer) select v_id, name from consumers;
  perform pg_notify('cards', v_id::text);
  return v_id;
end $$;

-- Which agent does this event still call for? Decided from the card as it is now, never from the event's own words.
-- No row means nothing is left to do: the work was done, the card moved on, or it is the admin's turn.
create function job_for(p_event bigint) returns table (agent text, step int) language plpgsql stable as $$
declare e events; c cards;
begin
  select * into e from events where id = p_event;
  if e.type = 'source.received' then
    if exists (select 1 from sources s where s.id = e.source_id and s.producer_done_at is null and s.failed_reason is null)
       and not exists (select 1 from events x where x.source_id = e.source_id and x.type = e.type and x.id > e.id) then
      return query select 'producer', 2;
    end if;
    return;
  end if;
  if e.type not in ('card.created', 'clip.edited', 'clip.checked', 'clip.approved', 'redo.requested', 'copy.revised',
                    'redo.limit_reached', 'card.stuck', 'card.resolved', 'decision.undone') then
    return;
  end if;
  -- Only the newest of a card's events counts.
  if exists (select 1 from events x where x.card_id = e.card_id and x.id > e.id and x.type in
      ('card.created', 'clip.edited', 'clip.checked', 'clip.approved', 'redo.requested', 'copy.revised',
       'redo.limit_reached', 'card.stuck', 'card.resolved', 'decision.undone')) then
    return;
  end if;
  select * into c from cards where id = e.card_id;
  if c.status = 'stuck' and c.stuck_owner = 'producer' then
    return query select 'producer', c.step;
  elsif c.status = 'open' and c.step in (2, 3, 4, 5, 7) then
    return query select s.actor, s.step from steps s where s.step = c.step;
  end if;
end $$;

-- An agent failed twice: the card waits for the admin. The step stays open.
create function fail_card(p_card bigint, p_run bigint, p_reason text) returns void language plpgsql as $$
declare c cards;
begin
  c := lock_card(p_card);
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, c.step, 'listener', 'listener', 'stuck', '{"owner": "admin"}', p_reason, p_run);
  update cards set status = 'stuck', stuck_owner = 'admin', stuck_reason = p_reason where id = c.id;  -- keeps redo_limit_hit
  perform emit('needs.admin', c.source_id, c.id, c.current_version, jsonb_build_object('reason', p_reason, 'step', c.step));
end $$;

-- Ends a run and settles its event: done, try once more, or hand it to the admin. Safe to call twice.
--   p_status: ok, crashed, timeout, or interrupted (the listener stopped; that is not the agent's failure)
create function finish_job(p_run bigint, p_status text, p_detail text default null, p_session text default null,
                           p_cost numeric default null, p_log text default null) returns text
language plpgsql security definer set search_path = cards, pg_temp as $$
declare
  r runs; d deliveries; v_reason text; v_name text;
begin
  if p_status is null or p_status not in ('ok', 'crashed', 'timeout', 'interrupted') then
    perform refuse('bad_run', 'A run ends ok, crashed, timeout or interrupted');
  end if;
  select * into r from runs where id = p_run;
  if r.event_id is null then perform refuse('bad_run', 'That run was not started from an event'); end if;
  select * into d from deliveries where event_id = r.event_id and consumer = 'agents' for update;
  perform 1 from sources where id = r.source_id for update;
  if r.card_id is not null then perform lock_card(r.card_id); end if;
  update runs set ended_at = clock_timestamp(), exit_status = p_status, session_id = p_session, cost_usd = p_cost,
         log_path = p_log where id = p_run and ended_at is null;
  if not found then return 'already'; end if;

  -- A Producer that picked something and exited cleanly has finished with the source.
  if r.agent = 'producer' and r.card_id is null and p_status = 'ok'
     and exists (select 1 from punches where run_id = r.id) then
    update sources set producer_done_at = clock_timestamp() where id = r.source_id and producer_done_at is null;
  end if;

  if not exists (select 1 from job_for(r.event_id)) then
    update deliveries set state = 'done', lease_expires_at = null where event_id = r.event_id and consumer = 'agents';
    return 'done';
  end if;

  if p_status = 'interrupted' and (select count(*) from runs where event_id = r.event_id) < 6 then
    update deliveries set state = 'pending', attempts = greatest(attempts - 1, 0), lease_expires_at = null,
           last_error = 'The listener stopped' where event_id = r.event_id and consumer = 'agents';
    return 'retry';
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
  v_name := case r.agent when 'checks' then 'The automatic checks' else 'The ' || initcap(r.agent) end;
  v_reason := format('%s failed twice: %s', v_name, v_reason);
  if r.card_id is null then
    update sources set failed_reason = v_reason where id = r.source_id;
    perform emit('needs.admin', r.source_id, null, null, jsonb_build_object('reason', v_reason));
  else
    perform fail_card(r.card_id, r.id, v_reason);
  end if;
  return 'failed';
end $$;

-- Claims the oldest event that has work for one of these agents and starts its run. Events with nothing left to do are
-- closed on the way. Events for agents that are not switched on stay pending. p_agents is {"editor": 1800, ...}: seconds.
create function start_next_job(p_agents jsonb) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare
  d deliveries; e events; c cards; j record; v_run bigint; v_token text; v_brief bigint; v_secs int; v_old bigint; v_event bigint;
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
    if v_brief is null then continue; end if;            -- no brief yet: the video waits

    v_secs := (p_agents ->> j.agent)::int;
    v_token := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
    insert into runs (agent, source_id, card_id, version, brief_id, event_id, step, token_hash, expires_at)
    values (j.agent, e.source_id, e.card_id, case when e.card_id is not null then c.current_version end, v_brief, e.id, j.step,
            encode(sha256(convert_to(v_token, 'UTF8')), 'hex'), clock_timestamp() + make_interval(secs => v_secs + 30))
    returning id into v_run;
    update deliveries set state = 'leased', attempts = attempts + 1,
           lease_expires_at = clock_timestamp() + make_interval(secs => v_secs + 60)
     where event_id = d.event_id and consumer = 'agents';
    return jsonb_build_object('run', v_run, 'token', v_token, 'agent', j.agent, 'seconds', v_secs, 'event', e.id,
      'source', e.source_id, 'card', e.card_id, 'version', c.current_version, 'step', j.step, 'attempt', d.attempts + 1);
  end loop;
  return null;
end $$;

-- A listener that has just started owns every run left open by the one before it.
create function recover() returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare v_run bigint; n int := 0;
begin
  for v_run in select id from runs where event_id is not null and ended_at is null order by id loop
    perform finish_job(v_run, 'interrupted');
    n := n + 1;
  end loop;
  return n;
end $$;

create function beat(p_pid int) returns void
language sql security definer set search_path = cards, pg_temp as $$
  insert into listener_status (beat_at, pid) values (clock_timestamp(), p_pid)
  on conflict (only_row) do update set beat_at = excluded.beat_at, pid = excluded.pid
$$;

-- The Producer has finished with a source. Picking nothing is a valid answer, and the note says why.
create function producer_done(p_token text, p_note text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; n int;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' then perform refuse('wrong_actor', 'Only the Producer finishes a source'); end if;
  if r.card_id is not null then perform refuse('bad_run', 'This run is about one card, not the whole source'); end if;
  perform need_text(p_note, 'note');
  update sources set producer_done_at = clock_timestamp(), producer_note = p_note where id = r.source_id;
  select count(*) into n from cards where source_id = r.source_id;
  return jsonb_build_object('result', 'done', 'source', r.source_id, 'cards', n);
end $$;

-- The admin sends a source back to the Producer after it failed twice.
create function retry_source(p_source bigint) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  perform owner_via();
  update sources set failed_reason = null where id = p_source and failed_reason is not null;
  if not found then perform refuse('not_stuck', format('Source %s is not waiting for you', p_source)); end if;
  perform emit('source.received', p_source, null, null, '{"retry": true}');
end $$;

-- As before, except: when the Producer failed while deciding about a card, resolving hands the decision back to it.
create or replace function resolve(p_card bigint, p_note text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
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
end $$;

-- As before, plus "job": what this run was started for.
alter function my_job(text) rename to job_context;
create function my_job(p_token text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs;
begin
  r := run_for(p_token);
  return job_context(p_token) || jsonb_build_object('job',
    jsonb_build_object('card', r.card_id, 'version', r.version, 'step', r.step));
end $$;

revoke all on all functions in schema cards from public;
revoke all on function job_context(text) from cards_agent, cards_publisher;
grant execute on function my_job(text) to cards_agent, cards_publisher;
grant execute on function producer_done to cards_agent;
grant execute on function start_next_job, finish_job, recover, beat to cards_listener;
grant execute on function retry_source to cards_admin, cards_telegram;
grant select on consumers, listener_status to cards_listener, cards_telegram, cards_publisher, cards_admin;
grant select (event_id, step) on runs to cards_listener, cards_telegram, cards_publisher, cards_admin;
