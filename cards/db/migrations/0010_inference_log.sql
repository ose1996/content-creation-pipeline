-- One row per model call from any role, the labeler included: what was asked for, what answered, tokens and cost (ADR-0002).
set local role cards_owner;
set local search_path = cards;

create table inference (
  id                 bigint generated always as identity primary key,
  at                 timestamptz not null default clock_timestamp(),
  role               text not null,
  run_id             bigint references runs,
  source_id          bigint references sources,
  card_id            bigint,
  version            int,
  model_asked        text not null,
  model_used         text,
  input_tokens       bigint,
  output_tokens      bigint,
  cache_read_tokens  bigint,
  cache_write_tokens bigint,
  cost_usd           numeric,
  turns              int,
  session_id         text,
  transcript         text,
  ended              text not null
);
create index on inference (at);
create trigger append_only before delete or update on inference for each row execute function forbid_change();
create trigger no_truncate before truncate on inference for each statement execute function forbid_change();

-- An agent's call is tied to its own run by its token; the listener's jobs (the labeler) name their role and source.
create function log_inference(p_token text, p jsonb) returns bigint
language plpgsql security definer set search_path = cards, pg_temp as $$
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
                         cache_read_tokens, cache_write_tokens, cost_usd, turns, session_id, transcript, ended)
  values (coalesce(r.agent, p ->> 'role'), r.id, coalesce(r.source_id, (p ->> 'source')::bigint), r.card_id, r.version,
          p ->> 'model_asked', p ->> 'model_used', (p ->> 'input_tokens')::bigint, (p ->> 'output_tokens')::bigint,
          (p ->> 'cache_read_tokens')::bigint, (p ->> 'cache_write_tokens')::bigint, (p ->> 'cost_usd')::numeric,
          (p ->> 'turns')::int, p ->> 'session_id', p ->> 'transcript', p ->> 'ended')
  returning id into v_id;
  return v_id;
end $$;

revoke all on function log_inference(text, jsonb) from public;
grant execute on function log_inference(text, jsonb) to cards_agent, cards_listener;
grant select on inference to cards_listener, cards_telegram, cards_publisher, cards_admin;
