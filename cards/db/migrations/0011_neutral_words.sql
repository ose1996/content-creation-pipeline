-- What the agents read about video types, and make_card's messages, say "they" and "the creator", whoever the creator is.
set local role cards_owner;
set local search_path = cards;

update video_types set about = 'Their face and words lead; footage only where it shows what they mean' where name = 'talking_head';
update video_types set about = 'The creator on camera, title and captions, little or no extra footage' where name = 'room_talking_head';
update video_types set about = 'A full set, with their explanation over it if they gave one' where name = 'live_lift';
update video_types set about = 'A narration they recorded on purpose, with matching footage' where name = 'voiceover';
update video_types set about = 'Physique, the food, their reason' where name = 'meal';
update video_types set about = 'The creator talking about food or diet' where name = 'diet_talk';
update video_types set about = 'Their physique throughout, with the date' where name = 'physique_checkin';

CREATE OR REPLACE FUNCTION cards.make_card(s sources, p_brief bigint, p_label text, p_start numeric, p_end numeric, p_point text, p_why text, p_type text, p_plan jsonb, p_time timestamp with time zone, p_replaces bigint, p_actor text, p_via text, p_run bigint)
 RETURNS jsonb
 LANGUAGE plpgsql
AS $function$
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
end $function$;
