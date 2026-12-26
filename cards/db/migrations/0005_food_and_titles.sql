-- Food clips only come from footage of them eating or preparing a meal, or from a voiceover. Two more automatic checks.
set local role cards_owner;
set local search_path = cards;

alter table video_types add column food boolean not null default false, add column retired boolean not null default false;
update video_types set food = true where name in ('meal', 'day_of_eating', 'diet_talk');
update video_types set retired = true where name = 'diet_talk';      -- kept for the cards that already have it

-- May food be talked about here? In a voiceover, or while the library says they are eating or preparing a meal.
create function food_source(p_source bigint, p_start numeric, p_end numeric) returns boolean language sql stable as $$
  select exists (select 1 from cards.sources where id = p_source and kind = 'voiceover')
      or exists (select 1 from cards.footage f where f.source_id = p_source and f.kind = 'meal'
                  and cards.same_moment(f.start_s, f.end_s, p_start, p_end))
$$;
revoke all on function food_source from public;

-- As in 0003, with the two rules about food.
create or replace function make_card(s sources, p_brief bigint, p_label text, p_start numeric, p_end numeric, p_point text, p_why text,
                          p_type text, p_plan jsonb, p_time timestamptz, p_replaces bigint, p_actor text, p_via text, p_run bigint)
returns jsonb language plpgsql as $$
declare v_card bigint; v_id bigint; t video_types; v_plan jsonb := coalesce(p_plan, '{}');
begin
  if p_start is null or p_end is null or p_start < 0 or p_end <= p_start or p_end > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_label, 'label');
  perform need_text(p_point, 'point');
  perform need_text(p_why, 'why it fits the brief');
  select * into t from video_types where name = p_type;
  if not found then perform refuse('bad_proof', format('There is no video type "%s"', p_type)); end if;
  if t.retired then perform refuse('retired_type', format('"%s" is no longer made', t.name)); end if;
  if t.food and (not food_source(s.id, p_start, p_end) or exists (
      select 1 from jsonb_array_elements(case when jsonb_typeof(v_plan -> 'stretches') = 'array' then v_plan -> 'stretches' else '[]' end) x
       where x ->> 'use' in ('voice', 'both')
         and not food_source(coalesce((x ->> 'source')::bigint, s.id), (x ->> 'start_s')::numeric, (x ->> 'end_s')::numeric))) then
    perform refuse('food_source', 'A food clip needs footage of them eating or preparing a meal, or a voiceover they recorded. Food talk from a live is not used');
  end if;
  if t.physique = 'opens' then
    v_plan := v_plan || '{"physique": true, "physique_why": "This type always opens on their physique"}';
  elsif t.physique = 'subject' then
    v_plan := v_plan || '{"physique": false, "physique_why": "Their physique is the whole clip"}';
  elsif coalesce((v_plan ->> 'physique')::boolean, false) then
    perform need_text(v_plan ->> 'physique_why', 'physique_why');
  else
    v_plan := v_plan || '{"physique": false}';
  end if;

  insert into cards (source_id, brief_id, label, start_s, end_s, point, step, replaces, type, plan)
  values (s.id, p_brief, p_label, p_start, p_end, p_point, 3, p_replaces, t.name, v_plan - 'stretches') returning id into v_card;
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

-- As in 0003, with "titles" and "food".
create or replace function check_proof(c cards, p_step int, p_result text, p_proof jsonb) returns jsonb language plpgsql as $$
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
                                  'copy_rules', 'whole_sentences', 'planned_words', 'set_unbroken', 'physique_fade', 'titles', 'food'] loop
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
end $$;

-- As in 0003, without the retired types, and with what kind of video each stretch is from.
create or replace function job_context(p_token text) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; v jsonb;
begin
  r := run_for(p_token);
  select jsonb_build_object('agent', r.agent, 'model', r.model, 'brief', to_jsonb(b) - 'created_at',
           'source', case when r.agent <> 'critic' then to_jsonb(s) end,
           'cards', (select coalesce(jsonb_agg(
              case when r.agent = 'critic' then
                jsonb_build_object('card', c.id, 'version', cv.version, 'clip_path', cv.clip_path, 'copy', cv.copy)
              else
                to_jsonb(c) || jsonb_build_object('version', to_jsonb(cv), 'last_redo', (
                  select jsonb_build_object('by', p.actor, 'scope', p.scope, 'reason', p.reason) from punches p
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
  if r.agent = 'producer' then
    v := v || jsonb_build_object('types', (select jsonb_agg(to_jsonb(t)) from video_types t where not t.retired),
      'shelf', (select coalesce(jsonb_agg(to_jsonb(h) - 'run_id'), '[]') from shelf h where h.source_id = r.source_id),
      'posted', (select coalesce(jsonb_agg(jsonb_build_object('platform', p.platform, 'title', p.title, 'caption', left(p.caption, 300),
                   'lesson', p.lesson, 'on', p.posted_at::date) order by p.posted_at desc), '[]') from published p));
  elsif r.agent = 'second_look' then
    v := v || jsonb_build_object('shelved', (select to_jsonb(h) - 'run_id' from shelf h join events e on h.id = (e.payload ->> 'shelf')::bigint
                                              where e.id = r.event_id));
  end if;
  return v;
end $$;
