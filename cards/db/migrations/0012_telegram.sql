-- Telegram, plain code (ADR-0003). Only the admin's account is obeyed, a button works once, and messages that could not be sent
-- yet wait here. Telegram hears only of what happens after the admin connected it.
set local role cards_owner;
set local search_path = cards;

insert into consumers values ('telegram');

create table telegram_owner (
  only_one   boolean primary key default true check (only_one),
  user_id    bigint not null,
  chat_id    bigint not null,
  claimed_at timestamptz not null default clock_timestamp()
);

create table messages (
  id              bigint generated always as identity primary key,
  kind            text not null check (kind in ('clip', 'alert')),
  event_id        bigint references events,
  card_id         bigint references cards,
  version         int,
  reason          text,
  created_at      timestamptz not null default clock_timestamp(),
  link            text,                    -- the clip on Drive, for this exact version
  sent_at         timestamptz,
  chat_message_id bigint,
  waiting         jsonb,                   -- what the admin's next words are for: {"for": "redo", "scope": "edit", "prompt": 12}
  answered_at     timestamptz,
  answer          jsonb,
  failures        int not null default 0,
  last_error      text,
  check (kind <> 'clip' or (card_id is not null and version is not null))
);
create unique index on messages (card_id, version) where kind = 'clip';
create unique index on messages (event_id) where event_id is not null;

-- Turns what happened into messages to send: a clip that is ready, and anything that waits for the admin.
create function telegram_take() returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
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
      elsif e.type in ('needs.admin', 'redo.limit_reached', 'work.paused', 'cap.reached') then
        insert into messages (kind, event_id, card_id, version, reason)
        values ('alert', e.id, e.card_id, e.version, case e.type
          when 'cap.reached' then format('The daily limit of %s AI runs is reached. Work goes on tomorrow', e.payload ->> 'runs')
          when 'redo.limit_reached' then 'This card used up its redos: ' || coalesce(e.payload ->> 'reason', '')
          else coalesce(e.payload ->> 'reason', e.type) end)
        returning id into v_id;
      end if;
    end if;
    update deliveries set state = 'done', lease_expires_at = null where event_id = e.id and consumer = 'telegram';
    n := n + (v_id is not null)::int;
  end loop;
  return n;
end $$;

-- The admin sends a clip that is waiting for a decision, for example one that was ready before Telegram was connected.
create function telegram_send(p_card bigint) returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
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

create function telegram_claim(p_user bigint, p_chat bigint) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  if exists (select 1 from telegram_owner) then perform refuse('taken', 'Telegram is already connected to an account'); end if;
  insert into telegram_owner (user_id, chat_id) values (p_user, p_chat);
end $$;

create function telegram_reset() returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  delete from telegram_owner;
end $$;

create function telegram_linked(p_msg bigint, p_link text) returns void
language sql security definer set search_path = cards, pg_temp as $$
  update messages set link = p_link where id = p_msg and link is null;
$$;

create function telegram_sent(p_msg bigint, p_chat_message bigint) returns void
language sql security definer set search_path = cards, pg_temp as $$
  update messages set sent_at = clock_timestamp(), chat_message_id = p_chat_message, last_error = null where id = p_msg;
$$;

-- Not sent, and why. A clip that could not be uploaded or sent three times becomes an alert instead.
create function telegram_failed(p_msg bigint, p_error text) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare m messages;
begin
  update messages set failures = failures + 1, last_error = left(p_error, 500) where id = p_msg returning * into m;
  if m.failures = 3 and m.kind = 'clip' then
    insert into messages (kind, card_id, version, reason)
    values ('alert', m.card_id, m.version, format('The clip could not be sent: %s. It is still waiting in cards status', left(p_error, 300)));
  end if;
  return m.failures;
end $$;

-- A message that no longer needs an answer: its clip moved on before it was sent.
create function telegram_skip(p_msg bigint, p_why text) returns void
language sql security definer set search_path = cards, pg_temp as $$
  update messages set answered_at = clock_timestamp(), answer = jsonb_build_object('skipped', p_why), waiting = null
   where id = p_msg and answered_at is null;
$$;

create function telegram_wait(p_msg bigint, p_waiting jsonb) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
begin
  if exists (select 1 from messages where id = p_msg and answered_at is not null) then
    perform refuse('answered', 'This was already answered');
  end if;
  update messages set waiting = null where waiting is not null and id <> p_msg;
  update messages set waiting = p_waiting where id = p_msg;
end $$;

-- The admin's answer, once. The words are kept exactly as typed; the decision itself is the database's own.
create function telegram_answer(p_msg bigint, p_result text, p_scope text default null, p_words text default null,
                                p_time timestamptz default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare m messages; r jsonb;
begin
  select * into m from messages where id = p_msg for update;
  if m.id is null then perform refuse('no_message', 'There is no such message'); end if;
  if m.answered_at is not null then perform refuse('answered', 'This was already answered'); end if;
  if m.kind = 'clip' and p_result in ('pass', 'redo', 'drop') then
    r := decide(m.card_id, m.version, p_result, p_scope,
                case when p_time is null then '{}'::jsonb else jsonb_build_object('post_time', p_time) end, p_words);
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

revoke all on function telegram_take, telegram_send, telegram_claim, telegram_reset, telegram_linked, telegram_sent, telegram_failed,
  telegram_skip, telegram_wait, telegram_answer from public;
grant execute on function telegram_take, telegram_claim, telegram_linked, telegram_sent, telegram_failed, telegram_skip, telegram_wait,
  telegram_answer to cards_telegram;
grant execute on function telegram_send, telegram_reset to cards_admin;
grant select on messages, telegram_owner to cards_telegram, cards_admin, cards_listener;
