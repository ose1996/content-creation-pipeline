-- The checks "live", "dates" and "opening" count too. Until now a clip that failed only "live" could not be sent back: the database saw no
-- failed check and refused the redo.
set local role cards_owner;
set local search_path = cards;

-- As in 0005, with the three names added.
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
                                  'copy_rules', 'whole_sentences', 'planned_words', 'set_unbroken', 'physique_fade', 'titles', 'food',
                                  'live', 'dates', 'opening'] loop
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
