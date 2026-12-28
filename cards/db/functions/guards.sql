-- Checks every function relies on: refusals, who is calling, locks and events (ADR-0008). Applied at every setup (ADR-0012).

CREATE OR REPLACE FUNCTION cards.check_not_repeat(p_card bigint, p_version integer, p_sha text, p_copy_hash text, p_edit text) RETURNS void
    LANGUAGE plpgsql
    AS $$
declare v int;
begin
  select version into v from card_versions
   where card_id = p_card and version <> p_version and video_sha256 = p_sha and copy_hash = p_copy_hash and edit_sha256 = p_edit limit 1;
  -- Held against the rules and found right: then nothing changes, and that is the answer (ADR-0034).
  if found and not exists (select 1 from punches where card_id = p_card and version = p_version - 1 and result = 'redo' and proof ? 'rules') then
    perform refuse('unchanged', format('The video, copy and edit plan are all the same as v%s of this card', v));
  end if;
end $$;

CREATE OR REPLACE FUNCTION cards.emit(p_type text, p_source bigint, p_card bigint, p_version integer, p_payload jsonb DEFAULT '{}'::jsonb) RETURNS bigint
    LANGUAGE plpgsql
    AS $$
declare v_id bigint;
begin
  insert into events (type, source_id, card_id, version, payload)
  values (p_type, p_source, p_card, p_version, coalesce(p_payload, '{}')) returning id into v_id;
  insert into deliveries (event_id, consumer) select v_id, name from consumers;
  perform pg_notify('cards', v_id::text);
  return v_id;
end $$;

CREATE OR REPLACE FUNCTION cards.forbid_change() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
begin
  raise exception '% is append-only', tg_table_name using errcode = 'P0001', detail = 'append_only';
end $$;

CREATE OR REPLACE FUNCTION cards.lock_card(p_card bigint) RETURNS cards.cards
    LANGUAGE plpgsql
    AS $$
declare c cards;
begin
  select * into c from cards where id = p_card for update;
  if not found then perform refuse('no_such_card', format('There is no card #%s', p_card)); end if;
  return c;
end $$;

CREATE OR REPLACE FUNCTION cards.need_number(p_proof jsonb, p_key text) RETURNS numeric
    LANGUAGE plpgsql
    AS $$
begin
  if jsonb_typeof(p_proof -> p_key) is distinct from 'number' then
    perform refuse('bad_proof', format('"%s" must be a number', p_key));
  end if;
  return (p_proof ->> p_key)::numeric;
end $$;

CREATE OR REPLACE FUNCTION cards.need_text(p_value text, p_name text) RETURNS void
    LANGUAGE plpgsql
    AS $$
begin
  if btrim(coalesce(p_value, '')) = '' then
    perform refuse('bad_proof', format('"%s" is missing', p_name));
  end if;
end $$;

-- Where an admin's decision came from, decided by the database login, never by the caller (ADR-0008).
CREATE OR REPLACE FUNCTION cards.owner_via() RETURNS text
    LANGUAGE plpgsql STABLE
    AS $$
declare v text;
begin
  select decides_as into v from logins where name = session_user;
  if v is null then perform refuse('not_admin', 'Only the admin can do this'); end if;
  return v;
end $$;

-- Every refusal carries a stable code in DETAIL and a plain sentence in the message.
CREATE OR REPLACE FUNCTION cards.refuse(p_code text, p_message text) RETURNS void
    LANGUAGE plpgsql
    AS $$
begin
  raise exception '%', p_message using errcode = 'P0001', detail = p_code;
end $$;

CREATE OR REPLACE FUNCTION cards.run_for(p_token text) RETURNS cards.runs
    LANGUAGE plpgsql
    AS $$
declare r runs;
begin
  select * into r from runs
   where token_hash = encode(sha256(convert_to(coalesce(p_token, ''), 'UTF8')), 'hex') for share;
  if not found then perform refuse('bad_token', 'This run token is not known'); end if;
  if r.ended_at is not null then perform refuse('token_used', 'This run has ended, so its token no longer works'); end if;
  if r.expires_at <= clock_timestamp() then perform refuse('token_expired', 'This run token has expired'); end if;
  return r;
end $$;
