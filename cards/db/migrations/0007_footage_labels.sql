-- New B-roll and photos get their labels by themselves: a look at the pictures says what is in them. The admin never names files.
set local role cards_owner;
set local search_path = cards;

insert into roles values ('labeler', true, false);
insert into role_models (role, model, set_by) values ('labeler', 'claude-sonnet-5-6', 'plan');

alter table sources add column labeled_at timestamptz, add column label_tries int not null default 0;
update sources set labeled_at = clock_timestamp() where kind = 'broll';          -- what is here already was labelled by hand

-- p_rows: [{kind, start, end, label, view, details}]. They take the place of the row that intake made from the file name.
-- p_dated: did the camera write the day? If not, nobody knows how old their physique is there, so it has no date until the admin says it.
create function save_labels(p_source bigint, p_rows jsonb, p_dated boolean) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare x jsonb; v_id bigint; n int := 0;
begin
  perform 1 from sources where id = p_source and kind = 'broll' for update;
  if not found then perform refuse('bad_proof', 'Only B-roll is labelled'); end if;
  if jsonb_typeof(p_rows) is distinct from 'array' or jsonb_array_length(p_rows) = 0 then
    perform refuse('bad_proof', 'Labels need at least one stretch');
  end if;
  delete from footage f where f.source_id = p_source and f.details ? 'unlabelled' and not exists (select 1 from uses u where u.footage_id = f.id);
  for x in select * from jsonb_array_elements(p_rows) loop
    v_id := add_footage(p_source, x ->> 'kind', (x ->> 'start')::numeric, (x ->> 'end')::numeric, x ->> 'label', x ->> 'view', null, x -> 'details');
    if x ->> 'kind' = 'physique' and not p_dated then update footage set filmed_at = null where id = v_id; end if;
    n := n + 1;
  end loop;
  update sources set labeled_at = clock_timestamp() where id = p_source;
  return n;
end $$;

create function label_failed(p_source bigint, p_name text, p_reason text) returns void
language plpgsql security definer set search_path = cards, pg_temp as $$
declare n int;
begin
  update sources set label_tries = label_tries + 1 where id = p_source returning label_tries into n;
  if n = 3 then perform tell_admin(format('%s could not be labelled: %s', p_name, p_reason)); end if;
end $$;

-- The admin's word for the day a video was filmed, for everything in it.
create function set_filmed(p_footage bigint, p_day date) returns int
language plpgsql security definer set search_path = cards, pg_temp as $$
declare n int;
begin
  perform owner_via();
  update footage set filmed_at = p_day + time '12:00', details = details || jsonb_build_object('filmed_on', p_day)
   where source_id = (select source_id from footage where id = p_footage);
  get diagnostics n = row_count;
  if n = 0 then perform refuse('no_such_footage', format('There is no footage %s', p_footage)); end if;
  return n;
end $$;

revoke all on function save_labels, label_failed, set_filmed from public;
grant execute on function save_labels, label_failed to cards_listener;
grant execute on function set_filmed to cards_admin;
