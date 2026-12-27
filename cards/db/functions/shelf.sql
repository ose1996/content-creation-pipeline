-- Moments set aside, brought back or given a second look. Applied at every setup (ADR-0012).

CREATE OR REPLACE FUNCTION cards.bring_back(p_shelf bigint, p_note text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare h shelf; v_via text;
begin
  v_via := owner_via();
  select * into h from shelf where id = p_shelf for update;
  if not found then perform refuse('no_such_card', format('There is nothing on the shelf with number %s', p_shelf)); end if;
  perform need_text(p_note, 'note');
  if h.look = 'waiting' then update shelf set look = 'agreed', look_note = 'The admin brought it back' where id = h.id; end if;
  return from_shelf(h, (select max(id) from briefs), p_note, null, null, null, 'admin', v_via, null);
end $$;

-- Takes something off the shelf: a moment becomes a card, a shelved card goes back to work.
CREATE OR REPLACE FUNCTION cards.from_shelf(h cards.shelf, p_brief bigint, p_note text, p_start numeric, p_end numeric, p_label text, p_actor text, p_via text, p_run bigint) RETURNS jsonb
    LANGUAGE plpgsql
    AS $$
declare s sources; c cards; p punches; v jsonb;
begin
  if h.state = 'returned' then perform refuse('not_waiting', format('Shelf %s was already brought back', h.id)); end if;
  if h.kind <> 'clip' then perform refuse('bad_result', 'This is saved audio or footage, not a clip'); end if;
  if h.card_id is null then
    select * into s from sources where id = h.source_id;
    v := make_card(s, p_brief, coalesce(p_label, h.label), coalesce(p_start, h.start_s), coalesce(p_end, h.end_s),
                   coalesce(nullif(h.point, ''), h.label), p_note, h.type,
                   jsonb_build_object('hook', '', 'notes', p_note, 'from_shelf', h.id, 'opener', false)
                   || case when h.use_by >= current_date then jsonb_build_object('post_by', h.use_by, 'post_by_why',
                        coalesce(nullif(h.use_by_why, ''), 'What is said there stops being true after that day')) else '{}' end, null, null, p_actor, p_via, p_run);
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

-- The admin sends a source back to the Producer after it failed twice.
CREATE OR REPLACE FUNCTION cards.retry_source(p_source bigint) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform owner_via();
  update sources set failed_reason = null where id = p_source and failed_reason is not null;
  if not found then perform refuse('not_stuck', format('Source %s is not waiting for you', p_source)); end if;
  perform emit('source.received', p_source, null, null, '{"retry": true}');
end $$;

-- The one second look. "make" puts it back to work, with a better start, end or title if one was found.
CREATE OR REPLACE FUNCTION cards.second_look(p_token text, p_choice text, p_note text, p_start numeric DEFAULT NULL::numeric, p_end numeric DEFAULT NULL::numeric, p_label text DEFAULT NULL::text, p_post_by date DEFAULT NULL::date, p_post_by_why text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; h shelf; v_same bigint;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is distinct from 'second_look' then perform refuse('wrong_actor', 'This is for the Producer''s second look'); end if;
  select x.* into h from shelf x join events e on x.id = (e.payload ->> 'shelf')::bigint where e.id = r.event_id for update of x;
  if h.look is distinct from 'waiting' then perform refuse('step_closed', 'This already had its second look'); end if;
  perform need_text(p_note, 'note');
  if p_choice = 'agree' then
    update shelf set look = 'agreed', look_note = p_note where id = h.id;
    return jsonb_build_object('result', 'agreed', 'shelf', h.id);
  elsif p_choice = 'make' then
    perform 1 from sources where id = h.source_id for update;      -- as pick_moment does, so two cannot slip in together
    select id into v_same from cards c where c.source_id = h.source_id and c.id is distinct from h.card_id
       and same_moment(c.start_s, c.end_s, coalesce(p_start, h.start_s), coalesce(p_end, h.end_s))
       and same_words(card_said(c), said(null, h.source_id, coalesce(p_start, h.start_s), coalesce(p_end, h.end_s))) order by id limit 1;
    if found then perform refuse('same_moment', format('Card #%s already covers this moment', v_same)); end if;
    if p_post_by is not null then
      perform need_text(p_post_by_why, 'post_by_why');
      h.use_by := p_post_by; h.use_by_why := p_post_by_why;
    end if;
    update shelf set look = 'make', look_note = p_note, use_by = h.use_by, use_by_why = h.use_by_why where id = h.id;
    return from_shelf(h, r.brief_id, p_note, p_start, p_end, p_label, 'producer', 'run', r.id);
  end if;
  perform refuse('bad_result', 'Choose agree or make');
end $$;

-- The Producer sets a moment or a waiting card aside. p_item: label, start_s, end_s, point, type, kind, reason, tried, rescue,
-- use_by, and off_direction: true for a drop. Saving live audio or footage is not a rejection, so it gets no second look.
CREATE OR REPLACE FUNCTION cards.shelve(p_token text, p_item jsonb, p_card bigint DEFAULT NULL::bigint) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; s sources; v_id bigint; v_kind text := coalesce(p_item ->> 'kind', 'clip');
        v_drop boolean := coalesce((p_item ->> 'off_direction')::boolean, false);
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is not null then perform refuse('wrong_actor', 'Only the Producer''s review sets moments aside'); end if;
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
  insert into shelf (source_id, kind, label, start_s, end_s, point, type, reason, tried, rescue, use_by, use_by_why, state, look, added_by, run_id)
  values (s.id, v_kind, p_item ->> 'label', (p_item ->> 'start_s')::numeric, (p_item ->> 'end_s')::numeric,
          coalesce(p_item ->> 'point', ''), coalesce(p_item ->> 'type', 'live_moment'), p_item ->> 'reason',
          coalesce(p_item ->> 'tried', ''), coalesce(p_item ->> 'rescue', ''), (p_item ->> 'use_by')::date, p_item ->> 'use_by_why',
          case when v_drop then 'dropped' else 'shelved' end, case when v_kind = 'clip' and not v_drop then 'waiting' end,
          'producer', r.id) returning id into v_id;
  if v_kind = 'clip' and not v_drop then
    perform emit('shelf.second_look', s.id, null, null, jsonb_build_object('shelf', v_id));
  end if;
  return jsonb_build_object('result', case when v_drop then 'dropped' else 'shelved' end, 'shelf', v_id);
end $$;

-- The Producer asks the admin about something it set aside (ADR-0023).
CREATE OR REPLACE FUNCTION cards.ask_shelf(p_token text, p_shelf bigint, p_question text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is not null then perform refuse('wrong_actor', 'Only the Producer''s review asks about the shelf'); end if;
  if not exists (select 1 from shelf where id = p_shelf and source_id = r.source_id) then
    perform refuse('out_of_scope', format('Shelf %s is not from this video', p_shelf));
  end if;
  perform question_shelf(p_shelf, p_question);
  return jsonb_build_object('result', 'asked', 'shelf', p_shelf);
end $$;

CREATE OR REPLACE FUNCTION cards.question_shelf(p_shelf bigint, p_question text) RETURNS void
    LANGUAGE plpgsql
    AS $$
declare h shelf;
begin
  perform need_text(p_question, 'question');
  select * into h from shelf where id = p_shelf for update;
  if h.id is null or h.state = 'returned' then perform refuse('not_waiting', format('Shelf %s is not waiting for anything', p_shelf)); end if;
  if h.question is not null then perform refuse('answered', format('Shelf %s was already asked about', p_shelf)); end if;
  update shelf set question = p_question where id = h.id;
  perform emit('shelf.question', h.source_id, null, null, jsonb_build_object('shelf', h.id));
end $$;

-- The admin's answer. No leaves it where it is; anything else goes to a second look with their words, also for saved audio.
CREATE OR REPLACE FUNCTION cards.answer_shelf(p_shelf bigint, p_words text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare h shelf; v_no boolean := lower(btrim(p_words, ' .!')) = 'no';
begin
  perform owner_via();
  perform need_text(p_words, 'answer');
  select * into h from shelf where id = p_shelf for update;
  if h.id is null or h.question is null or h.state = 'returned' then perform refuse('not_waiting', format('Shelf %s has no open question', p_shelf)); end if;
  if h.answer is not null then perform refuse('answered', 'This was already answered'); end if;
  update shelf set answer = p_words, state = case when v_no then state else 'shelved' end, kind = case when v_no then kind else 'clip' end,
         look = case when v_no then look else 'waiting' end where id = h.id;
  if not v_no then perform emit('shelf.second_look', h.source_id, null, null, jsonb_build_object('shelf', h.id)); end if;
  return jsonb_build_object('result', case when v_no then 'left' else 'second_look' end, 'shelf', h.id);
end $$;

-- Puts a card on the shelf as it is now. Returns the shelf number.
CREATE OR REPLACE FUNCTION cards.shelve_card(c cards.cards, p_actor text, p_via text, p_run bigint, p_reason text, p_tried text, p_rescue text, p_look text) RETURNS bigint
    LANGUAGE plpgsql
    AS $$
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

-- The admin says until when a clip makes sense, or takes that back with no date.
CREATE OR REPLACE FUNCTION cards.set_post_by(p_card bigint, p_date date, p_why text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards;
begin
  perform owner_via();
  c := lock_card(p_card);
  if p_date is not null then perform need_text(p_why, 'why'); end if;
  update cards set post_by = p_date, post_by_why = case when p_date is not null then p_why end, post_by_told = false where id = c.id;
end $$;

-- Once for each clip: it still waits for an answer and its last day is near. A clip that only just came says its date itself.
CREATE OR REPLACE FUNCTION cards.remind_post_by() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; n int := 0;
begin
  for c in select * from cards where status = 'open' and step = 6 and not post_by_told and post_by between current_date and current_date + 2
           order by id for update skip locked loop
    if (select max(created_at) from events where card_id = c.id and type = 'clip.ready') < clock_timestamp() - interval '12 hours' then
      insert into messages (kind, card_id, version, reason, link)
      select 'alert', c.id, c.current_version, format('It still waits for your answer, and it should be posted by %s: %s. Its buttons are in the message it came with.',
             to_char(c.post_by, 'FMDy FMDD Mon'), rtrim(c.post_by_why, '.')),
             (select link from messages where card_id = c.id and kind = 'clip' order by id desc limit 1)
       where exists (select 1 from telegram_owner);
      update cards set post_by_told = true where id = c.id;
      n := n + 1;
    end if;
  end loop;
  return n;
end $$;

-- The admin had shelve_after to answer. A clip they put on hold themselves stays where it is.
CREATE OR REPLACE FUNCTION cards.shelve_unanswered() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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
