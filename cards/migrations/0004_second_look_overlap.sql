-- A second look may not make a clip of a moment that another card already covers. The admin may, with bring_back.
set local role cards_owner;
set local search_path = cards;

create or replace function second_look(p_token text, p_choice text, p_note text, p_start numeric default null, p_end numeric default null,
                            p_label text default null) returns jsonb
language plpgsql security definer set search_path = cards, pg_temp as $$
declare r runs; h shelf; v_same bigint;
begin
  r := run_for(p_token);
  if r.agent <> 'second_look' then perform refuse('wrong_actor', 'This is for the second look'); end if;
  select x.* into h from shelf x join events e on x.id = (e.payload ->> 'shelf')::bigint where e.id = r.event_id for update of x;
  if h.look is distinct from 'waiting' then perform refuse('step_closed', 'This already had its second look'); end if;
  perform need_text(p_note, 'note');
  if p_choice = 'agree' then
    update shelf set look = 'agreed', look_note = p_note where id = h.id;
    return jsonb_build_object('result', 'agreed', 'shelf', h.id);
  elsif p_choice = 'make' then
    perform 1 from sources where id = h.source_id for update;      -- as pick_moment does, so two cannot slip in together
    select id into v_same from cards c where c.source_id = h.source_id and c.id is distinct from h.card_id
       and same_moment(c.start_s, c.end_s, coalesce(p_start, h.start_s), coalesce(p_end, h.end_s)) order by id limit 1;
    if found then perform refuse('same_moment', format('Card #%s already covers this moment', v_same)); end if;
    update shelf set look = 'make', look_note = p_note where id = h.id;
    return from_shelf(h, r.brief_id, p_note, p_start, p_end, p_label, 'second_look', 'run', r.id);
  end if;
  perform refuse('bad_result', 'Choose agree or make');
end $$;
