-- The Producer's main work in passes (ADR-0016): picture, words and match save what they find, and the review, its main run, makes
-- the cards. Each pass is switched on by itself; with none of them, the main run does everything alone.

-- The run of one of the Producer's passes over a whole video. A null pass: its main run, the review.
CREATE OR REPLACE FUNCTION cards.pass_run(p_token text, p_pass text) RETURNS cards.runs
    LANGUAGE plpgsql
    AS $$
declare r runs;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is distinct from p_pass then
    perform refuse('wrong_actor', format('Only the Producer''s %s does this', coalesce(p_pass || ' pass', 'review')));
  end if;
  if r.card_id is not null then perform refuse('bad_run', 'This run is about one card, not the whole video'); end if;
  return r;
end $$;

-- The picture pass saves what it sees, in the pack's kinds and views. Returns how many were saved.
CREATE OR REPLACE FUNCTION cards.see(p_token text, p_items jsonb) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; s sources; x jsonb; k footage_kinds; n int := 0;
begin
  r := pass_run(p_token, 'picture');
  select * into s from sources where id = r.source_id;
  if jsonb_typeof(p_items) is distinct from 'array' or jsonb_array_length(p_items) = 0 then
    perform refuse('bad_proof', 'Give a list of what is seen');
  end if;
  for x in select * from jsonb_array_elements(p_items) loop
    if need_number(x, 'start_s') < 0 or need_number(x, 'end_s') <= (x ->> 'start_s')::numeric or (x ->> 'end_s')::numeric > s.duration_s then
      perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
    end if;
    perform need_text(x ->> 'what', 'what');
    if x ->> 'kind' is not null then
      select * into k from footage_kinds where name = x ->> 'kind' and not retired;
      if not found then
        perform refuse('bad_proof', format('There is no kind "%s". Kinds: %s, or none', x ->> 'kind',
                                           (select string_agg(name, ', ' order by name) from footage_kinds where not retired)));
      end if;
      if x ->> 'view' is not null and not (x ->> 'view' = any (coalesce(k.views, '{}'))) then
        perform refuse('bad_proof', format('The views of %s are: %s', k.name, coalesce(array_to_string(k.views, ', '), 'none')));
      end if;
    elsif x ->> 'view' is not null then
      perform refuse('bad_proof', 'A view goes with a kind');
    end if;
    insert into seen (source_id, start_s, end_s, kind, view, what, people, sound, run_id)
    values (s.id, (x ->> 'start_s')::numeric, (x ->> 'end_s')::numeric, x ->> 'kind', x ->> 'view', x ->> 'what',
            coalesce(x ->> 'people', ''), coalesce(x ->> 'sound', ''), r.id);
    n := n + 1;
  end loop;
  return n;
end $$;

-- The words pass saves a moment it found. Weak ones too, with why: the review decides.
CREATE OR REPLACE FUNCTION cards.propose(p_token text, p_item jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; s sources; v_id bigint; a numeric; b numeric;
begin
  r := pass_run(p_token, 'words');
  select * into s from sources where id = r.source_id for update;
  a := need_number(p_item, 'start_s');
  b := need_number(p_item, 'end_s');
  if a < 0 or b <= a or b > s.duration_s then
    perform refuse('bad_proof', format('Start and end must be in order and inside the video (0 to %s s)', s.duration_s));
  end if;
  perform need_text(p_item ->> 'label', 'label');
  perform need_text(p_item ->> 'point', 'point');
  perform need_text(p_item ->> 'hook', 'hook');
  perform need_text(p_item ->> 'stay', 'stay');
  if p_item ->> 'type' is not null and not exists (select 1 from video_types where name = p_item ->> 'type' and not retired) then
    perform refuse('bad_proof', format('There is no video type "%s"', p_item ->> 'type'));
  end if;
  select id into v_id from cards c where c.source_id = s.id and same_moment(c.start_s, c.end_s, a, b)
     and same_words(card_said(c), said(null, s.id, a, b)) order by id limit 1;
  if found then perform refuse('same_moment', format('Card #%s already covers this moment', v_id)); end if;
  select id into v_id from shelf h where h.source_id = s.id and h.kind = 'clip' and h.state <> 'returned'
     and same_moment(h.start_s, h.end_s, a, b) order by id limit 1;
  if found then perform refuse('same_moment', format('This moment is already on the shelf as %s', v_id)); end if;
  select id into v_id from candidates c where c.source_id = s.id and same_moment(c.start_s, c.end_s, a, b) order by id limit 1;
  if found then perform refuse('same_moment', format('Moment %s already covers this', v_id)); end if;
  insert into candidates (source_id, label, start_s, end_s, point, plan, run_id)
  values (s.id, p_item ->> 'label', a, b, p_item ->> 'point', p_item - 'label' - 'start_s' - 'end_s' - 'point', r.id)
  returning id into v_id;
  return jsonb_build_object('result', 'saved', 'moment', v_id);
end $$;

-- The match pass gives a moment footage from the same day, with what each is for: a stretch of this video ({start_s, end_s, use}), or
-- footage from the library filmed that day ({footage, use}).
CREATE OR REPLACE FUNCTION cards.match_footage(p_token text, p_moment bigint, p_footage jsonb, p_note text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; s sources; c candidates; x jsonb; f footage; v_on timestamptz;
begin
  r := pass_run(p_token, 'match');
  select * into s from sources where id = r.source_id;
  select * into c from candidates where id = p_moment and source_id = s.id for update;
  if not found then perform refuse('bad_proof', format('There is no moment %s in this video', p_moment)); end if;
  perform need_text(p_note, 'note');
  if jsonb_typeof(p_footage) is distinct from 'array' then perform refuse('bad_proof', 'footage is a list, empty when nothing fits'); end if;
  for x in select * from jsonb_array_elements(p_footage) loop
    perform need_text(x ->> 'use', 'use');
    if x ->> 'footage' is null then
      if need_number(x, 'start_s') < 0 or need_number(x, 'end_s') <= (x ->> 'start_s')::numeric or (x ->> 'end_s')::numeric > s.duration_s then
        perform refuse('bad_proof', format('A stretch of this video needs a start and end inside it (0 to %s s)', s.duration_s));
      end if;
      continue;
    end if;
    select * into f from footage where id = need_number(x, 'footage')::bigint;
    if not found then perform refuse('bad_proof', format('There is no footage %s', x ->> 'footage')); end if;
    v_on := coalesce(f.filmed_at, (select filmed_at from sources where id = f.source_id));
    if s.filmed_at is null or v_on is null or v_on::date <> s.filmed_at::date then
      perform refuse('bad_proof', format('Footage %s was not filmed on the day of this video', f.id));
    end if;
  end loop;
  update candidates set footage = p_footage, match_note = p_note where id = c.id;
  return jsonb_build_object('result', 'saved', 'moment', c.id, 'footage', jsonb_array_length(p_footage));
end $$;

-- A pass says it has finished with the video. The next one starts from the same event (finish_job).
CREATE OR REPLACE FUNCTION cards.pass_done(p_token text, p_note text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs;
begin
  r := run_for(p_token);
  if r.agent <> 'producer' or r.pass is null or r.pass not in ('picture', 'words', 'match') then
    perform refuse('wrong_actor', 'Only a pass of the Producer finishes this way');
  end if;
  perform need_text(p_note, 'note');
  insert into passes_done (source_id, pass, run_id, note) values (r.source_id, r.pass, r.id, p_note)
  on conflict (source_id, pass) do update set run_id = excluded.run_id, note = excluded.note, created_at = clock_timestamp();
  return jsonb_build_object('result', 'done', 'pass', r.pass, 'source', r.source_id);
end $$;

-- Moments the words pass found that no card, shelf item or drop covers yet.
CREATE OR REPLACE FUNCTION cards.uncovered(p_source bigint) RETURNS SETOF bigint
    LANGUAGE sql STABLE
    AS $$
  select c.id from candidates c
   where c.source_id = p_source
     and not exists (select 1 from cards k where k.source_id = c.source_id and card_said(k) && numrange(c.start_s, c.end_s))
     and not exists (select 1 from card_stretches x where x.source_id = c.source_id and x.start_s < c.end_s and c.start_s < x.end_s)
     and not exists (select 1 from shelf h where h.source_id = c.source_id and h.start_s < c.end_s and c.start_s < h.end_s)
   order by c.id
$$;
