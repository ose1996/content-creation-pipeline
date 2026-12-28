-- Telegram's side: messages, the one account it obeys, answers that work once. Applied at every setup (ADR-0012).

-- The admin's answer, once. The words are kept exactly as typed; the decision itself is the database's own.
CREATE OR REPLACE FUNCTION cards.telegram_answer(p_msg bigint, p_result text, p_scope text DEFAULT NULL::text, p_words text DEFAULT NULL::text, p_time timestamp with time zone DEFAULT NULL::timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare m messages; r jsonb;
begin
  select * into m from messages where id = p_msg for update;
  if m.id is null then perform refuse('no_message', 'There is no such message'); end if;
  if m.answered_at is not null then perform refuse('answered', 'This was already answered'); end if;
  if m.kind = 'proposal' and p_result in ('yes', 'no') then
    r := decide_proposal(m.proposal_id, p_result = 'yes', p_words);
  elsif m.kind = 'proposal' and p_result = 'rollback' then
    r := roll_back(m.proposal_id);
  elsif m.kind = 'proposal' and p_result = 'keep' then
    r := jsonb_build_object('result', 'keep');
  elsif m.kind = 'clip' and p_result = 'redo' and p_scope = 'rules' then      -- not the admin's words, so nothing to learn from (ADR-0034)
    r := decide(m.card_id, m.version, 'redo', 'edit', '{"rules": true}', 'Hold it against the rules as they are now');
  elsif m.kind = 'clip' and p_result in ('pass', 'redo', 'drop') then
    r := decide(m.card_id, m.version, p_result, p_scope,
                case when p_time is null then '{}'::jsonb else jsonb_build_object('post_time', p_time) end, p_words);
  elsif m.kind = 'question' and p_result = 'answer' then
    r := answer_shelf(m.shelf_id, p_words);
  elsif m.kind = 'question' and p_result = 'no' then
    r := answer_shelf(m.shelf_id, 'no');
  elsif m.fits is not null and p_result = 'others' then
    r := post_others(m.card_id, m.version, m.fits);
  elsif m.card_id is not null and p_result = 'drop' then
    r := decide(m.card_id, m.version, 'drop', null, '{}', p_words);
  elsif m.card_id is not null and p_result = 'answer' then
    r := resolve(m.card_id, p_words);
  else
    perform refuse('bad_result', 'There is nothing to decide here');
  end if;
  update messages set answered_at = clock_timestamp(), waiting = null,
         answer = jsonb_strip_nulls(jsonb_build_object('result', p_result, 'scope', p_scope, 'words', p_words, 'post_time', p_time))
   where id = p_msg;
  return r;
end $$;

-- The admin's tags for someone in a clip: {"instagram": "name"}, or {} for none. They count for every clip of that video (ADR-0036).
CREATE OR REPLACE FUNCTION cards.telegram_tag(p_msg bigint, p_who text, p_tags jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_source bigint;
begin
  perform owner_via();
  select c.source_id into v_source from messages m join cards c on c.id = m.card_id where m.id = p_msg;
  if v_source is null then perform refuse('no_message', 'There is no such clip'); end if;
  perform need_text(p_who, 'who');
  delete from tags where source_id = v_source and who = lower(btrim(p_who));
  insert into tags (source_id, who, platform, handle) select v_source, lower(btrim(p_who)), key, value from jsonb_each_text(p_tags);
  if p_tags = '{}' then insert into tags (source_id, who) values (v_source, lower(btrim(p_who))); end if;
  update messages set waiting = null where id = p_msg;
end $$;

-- The people a version shows, by the Editor, with their tags: {"people": [...], "tags": {"instagram": ["name"]}}
CREATE OR REPLACE FUNCTION cards.clip_people(p_card bigint, p_version integer) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  with who as (select distinct lower(btrim(w)) as name from jsonb_array_elements_text(coalesce((select proof -> 'handover' -> 'with_them' from punches
                  where card_id = p_card and version = p_version and step = 3 and result = 'pass' order by id desc limit 1), '[]')) w where btrim(w) <> ''),
       t as (select t.* from tags t join cards c on c.source_id = t.source_id and c.id = p_card join who on who.name = t.who)
  select jsonb_build_object('people', (select coalesce(jsonb_agg(jsonb_build_object('who', name, 'asked', exists (select 1 from t where t.who = name)) order by name), '[]') from who),
                            'tags', (select coalesce(jsonb_object_agg(platform, handles), '{}') from (select platform, jsonb_agg(distinct handle) handles from t
                                      where platform is not null group by platform) x))
$$;

CREATE OR REPLACE FUNCTION cards.telegram_claim(p_user bigint, p_chat bigint) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  if exists (select 1 from telegram_owner) then perform refuse('taken', 'Telegram is already connected to an account'); end if;
  insert into telegram_owner (user_id, chat_id) values (p_user, p_chat);
end $$;

-- Not sent, and why. A clip that could not be uploaded or sent three times becomes an alert instead.
CREATE OR REPLACE FUNCTION cards.telegram_failed(p_msg bigint, p_error text) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare m messages;
begin
  update messages set failures = failures + 1, last_error = left(p_error, 500) where id = p_msg returning * into m;
  if m.failures = 3 and m.kind = 'clip' then
    insert into messages (kind, card_id, version, reason)
    values ('alert', m.card_id, m.version, format('The clip could not be sent: %s. It is still waiting in cards status', left(p_error, 300)));
  end if;
  return m.failures;
end $$;

CREATE OR REPLACE FUNCTION cards.telegram_linked(p_msg bigint, p_link text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare m messages;
begin
  update messages set link = p_link where id = p_msg and link is null returning * into m;
  if found and m.kind = 'clip' then
    perform emit('clip.uploaded', (select source_id from cards where id = m.card_id), m.card_id, m.version);      -- ADR-0022
  end if;
end $$;

CREATE OR REPLACE FUNCTION cards.telegram_reset() RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  delete from telegram_owner;
end $$;

-- The admin sends a clip that is waiting for a decision, for example one that was ready before Telegram was connected.
CREATE OR REPLACE FUNCTION cards.telegram_send(p_card bigint) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; v_id bigint;
begin
  select * into c from cards where id = p_card;
  if c.id is null then perform refuse('no_card', format('There is no card #%s', p_card)); end if;
  if c.status <> 'open' or c.step <> 6 then perform refuse('not_waiting', format('Card #%s is not waiting for a decision', c.id)); end if;
  if not exists (select 1 from telegram_owner) then perform refuse('no_telegram', 'Telegram is not connected: run cards telegram setup'); end if;
  insert into messages (kind, card_id, version) values ('clip', c.id, c.current_version) on conflict do nothing returning id into v_id;
  if v_id is null then perform refuse('already_sent', format('Card #%s v%s was already sent', c.id, c.current_version)); end if;
  return v_id;
end $$;

-- The admin asks for a video's summary again, for example one that was reviewed before there were summaries.
CREATE OR REPLACE FUNCTION cards.telegram_send_review(p_source bigint) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  if not exists (select 1 from sources where id = p_source and producer_done_at is not null) then
    perform refuse('not_waiting', format('Video %s has not been reviewed', p_source));
  end if;
  perform emit('source.reviewed', p_source, null, null);
end $$;

CREATE OR REPLACE FUNCTION cards.telegram_ask(p_shelf bigint, p_question text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform owner_via();
  perform question_shelf(p_shelf, p_question);
end $$;

CREATE OR REPLACE FUNCTION cards.telegram_sent(p_msg bigint, p_chat_message bigint) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  update messages set sent_at = clock_timestamp(), chat_message_id = p_chat_message, last_error = null where id = p_msg;
$$;

-- A message that no longer needs an answer: its clip moved on before it was sent.
CREATE OR REPLACE FUNCTION cards.telegram_skip(p_msg bigint, p_why text) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  update messages set answered_at = clock_timestamp(), answer = jsonb_build_object('skipped', p_why), waiting = null
   where id = p_msg and answered_at is null;
$$;

-- Turns what happened into messages to send: a clip that is ready, and anything that waits for the admin.
CREATE OR REPLACE FUNCTION cards.telegram_take() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare o telegram_owner; e events; v_id bigint; n int := 0;
begin
  select * into o from telegram_owner;
  for e in select x.* from deliveries d join events x on x.id = d.event_id
            where d.consumer = 'telegram' and d.state = 'pending' order by d.event_id for update of d skip locked loop
    v_id := null;
    if o.user_id is not null and e.created_at >= o.claimed_at then
      if e.type = 'clip.ready' then
        insert into messages (kind, event_id, card_id, version) values ('clip', e.id, e.card_id, e.version)
        on conflict do nothing returning id into v_id;
      elsif e.type = 'source.reviewed' then
        insert into messages (kind, event_id, source_id) values ('review', e.id, e.source_id) returning id into v_id;
      elsif e.type = 'shelf.question' then
        insert into messages (kind, event_id, source_id, shelf_id) values ('question', e.id, e.source_id, (e.payload ->> 'shelf')::bigint) returning id into v_id;
      elsif e.type in ('needs.admin', 'footage.needed', 'work.paused', 'cap.reached') then      -- a used up redo is the Producer's to decide first
        insert into messages (kind, event_id, card_id, version, reason)
        values ('alert', e.id, e.card_id, e.version, case e.type
          when 'cap.reached' then format('The daily limit of %s AI runs is reached. Work goes on tomorrow', e.payload ->> 'runs')
          else coalesce(e.payload ->> 'reason', e.type) end)
        returning id into v_id;
      end if;
    end if;
    update deliveries set state = 'done', lease_expires_at = null where event_id = e.id and consumer = 'telegram';
    n := n + (v_id is not null)::int;
  end loop;
  return n;
end $$;

CREATE OR REPLACE FUNCTION cards.telegram_wait(p_msg bigint, p_waiting jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  if exists (select 1 from messages where id = p_msg and answered_at is not null) then
    perform refuse('answered', 'This was already answered');
  end if;
  update messages set waiting = null where waiting is not null and id <> p_msg;
  update messages set waiting = p_waiting where id = p_msg;
end $$;
