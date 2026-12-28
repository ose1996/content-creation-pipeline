-- Videos, footage and words coming in. Applied at every setup (ADR-0012).

CREATE OR REPLACE FUNCTION cards.add_footage(p_source bigint, p_kind text, p_start numeric, p_end numeric, p_label text DEFAULT ''::text, p_view text DEFAULT NULL::text, p_filmed timestamp with time zone DEFAULT NULL::timestamp with time zone, p_details jsonb DEFAULT '{}'::jsonb) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_id bigint; s sources;
begin
  select * into s from sources where id = p_source;
  if not found or p_start < 0 or p_end <= p_start or p_end > s.duration_s + 0.1 then
    perform refuse('bad_proof', 'Footage needs a known video and a start and end inside it');
  end if;
  insert into footage (source_id, kind, start_s, end_s, label, view, filmed_at, details)
  values (s.id, p_kind, p_start, p_end, coalesce(p_label, ''), p_view, coalesce(p_filmed, s.filmed_at), coalesce(p_details, '{}'))
  on conflict (source_id, kind, start_s, end_s) do update set label = excluded.label, view = excluded.view, details = excluded.details
  returning id into v_id;
  return v_id;
end $$;

-- p_lines: [[start, end, "words"], ...]. A video's lines are written once.
CREATE OR REPLACE FUNCTION cards.add_lines(p_source bigint, p_lines jsonb) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare n int;
begin
  if exists (select 1 from lines where source_id = p_source) then return 0; end if;
  insert into lines (source_id, start_s, end_s, words)
  select p_source, (x ->> 0)::numeric, (x ->> 1)::numeric, x ->> 2 from jsonb_array_elements(p_lines) x where btrim(x ->> 2) <> '';
  get diagnostics n = row_count;
  return n;
end $$;

CREATE OR REPLACE FUNCTION cards.add_source(p_path text, p_hash text, p_duration numeric, p_transcript text DEFAULT NULL::text, p_kind text DEFAULT 'live'::text, p_filmed timestamp with time zone DEFAULT NULL::timestamp with time zone, p_origin jsonb DEFAULT '{}'::jsonb, p_look boolean DEFAULT true) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_id bigint; v_look boolean := p_look and p_kind <> 'broll';          -- B-roll never starts a post
begin
  insert into sources (path, content_hash, duration_s, transcript_path, kind, filmed_at, origin, producer_done_at, producer_note)
  values (p_path, p_hash, p_duration, p_transcript, p_kind, p_filmed, coalesce(p_origin, '{}'),
          case when not v_look then clock_timestamp() end, case when not v_look then 'Added to the library only' end)
  on conflict (content_hash) do nothing returning id into v_id;
  if v_id is null then
    select id into v_id from sources where content_hash = p_hash;
    perform refuse('source_exists', format('This video is already source %s', v_id));
  end if;
  perform emit(case when v_look then 'source.received' else 'source.added' end, v_id, null, null, jsonb_build_object('content_hash', p_hash));
  return v_id;
end $$;

CREATE OR REPLACE FUNCTION cards.find_footage(p_token text, p_kind text DEFAULT NULL::text, p_words text DEFAULT NULL::text, p_day date DEFAULT NULL::date) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform library_run(p_token);
  return (select coalesce(jsonb_agg(to_jsonb(x)), '[]') from (
    select f.id footage, f.source_id source, s.path, s.content_hash, s.origin, f.kind, f.label, f.view, f.start_s, f.end_s,
           f.filmed_at::date filmed_on, f.details,
           (select count(distinct u.card_id) from uses u join cards c on c.id = u.card_id
             where u.source_id = f.source_id and u.how = 'picture' and same_moment(u.start_s, u.end_s, f.start_s, f.end_s)
               and c.status not in ('dropped', 'shelved')) times_used
      from footage f join sources s on s.id = f.source_id where (p_kind is null or f.kind = p_kind)
       and (p_words is null or f.label ilike '%' || p_words || '%' or f.details::text ilike '%' || p_words || '%')
       and (p_day is null or coalesce(f.filmed_at, s.filmed_at)::date = p_day)
     order by f.filmed_at desc nulls last, f.id limit 100) x);
end $$;

CREATE OR REPLACE FUNCTION cards.find_lines(p_token text, p_words text, p_limit integer DEFAULT 30) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  perform library_run(p_token);
  return (select coalesce(jsonb_agg(to_jsonb(x)), '[]') from (
    select l.source_id source, l.start_s, l.end_s, l.words, s.filmed_at::date said_on
      from lines l join sources s on s.id = l.source_id where l.search @@ websearch_to_tsquery('english', p_words)
     order by ts_rank(l.search, websearch_to_tsquery('english', p_words)) desc, l.id limit least(p_limit, 100)) x);
end $$;

-- Is this video away from what keeps the topic out? Only known once the picture pass looked at it (ADR-0026).
CREATE OR REPLACE FUNCTION cards.topic_free(p_topic text, p_source bigint) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  select exists (select 1 from cards.topics t where t.name = p_topic and cardinality(t.away_from) > 0
                    and exists (select 1 from cards.seen x where x.source_id = p_source)
                    and not exists (select 1 from cards.seen x where x.source_id = p_source and x.kind = any (t.away_from))
                    and not exists (select 1 from cards.footage f where f.source_id = p_source and f.kind = any (t.away_from)))
$$;

-- May a restricted topic be talked about here? In a voiceover if the topic allows it, over footage of one of its kinds (ADR-0009), or in a
-- video that is free for it.
CREATE OR REPLACE FUNCTION cards.topic_source(p_topic text, p_source bigint, p_start numeric, p_end numeric) RETURNS boolean
    LANGUAGE sql STABLE
    AS $$
  select exists (select 1 from cards.sources s join cards.topics t on t.name = p_topic where s.id = p_source and s.kind = 'voiceover' and t.voiceover)
      or exists (select 1 from cards.footage f join cards.topics t on t.name = p_topic
                  where f.source_id = p_source and f.kind = any (t.kinds) and cards.same_moment(f.start_s, f.end_s, p_start, p_end))
      or cards.topic_free(p_topic, p_source)
$$;

CREATE OR REPLACE FUNCTION cards.label_failed(p_source bigint, p_name text, p_reason text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare n int;
begin
  update sources set label_tries = label_tries + 1 where id = p_source returning label_tries into n;
  if n = 3 then perform tell_admin(format('%s could not be labelled: %s', p_name, p_reason)); end if;
end $$;

CREATE OR REPLACE FUNCTION cards.library_run(p_token text) RETURNS cards.runs
    LANGUAGE plpgsql
    AS $$
declare r runs;
begin
  r := run_for(p_token);
  if r.agent not in ('producer', 'editor') then perform refuse('wrong_actor', 'This agent does not use the library'); end if;
  return r;
end $$;

CREATE OR REPLACE FUNCTION cards.note_arrival(p_id text, p_folder text, p_name text, p_size bigint, p_source bigint, p_error text DEFAULT NULL::text) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  insert into arrivals (drive_id, folder, name, size, state, source_id, error)
  values (p_id, p_folder, p_name, p_size, case when p_error is null then 'done' else 'failed' end, p_source, p_error)
  on conflict (drive_id) do update set state = excluded.state, source_id = excluded.source_id, error = excluded.error,
    tries = arrivals.tries + 1, seen_at = clock_timestamp()
$$;

-- Stretches the Editor may open on: the opener's footage kind, filmed in the last opener_days, not from the video the last approved or
-- posted clip opened on; the first of the kind's views before the rest, unused before used, newest first. If nothing fits, the admin is
-- told once a day what to film (ADR-0009).
-- p_latest: only what was filmed on the last day there is, also when the last post opened on it (ADR-0032).
CREATE OR REPLACE FUNCTION cards.opener_for(p_token text, p_latest boolean DEFAULT false) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; v jsonb; v_last bigint; o settings; v_first text;
begin
  r := run_for(p_token);
  if r.agent <> 'editor' then perform refuse('wrong_actor', 'Only the Editor chooses footage'); end if;
  select * into o from settings;
  if o.opener_kind is null then return '[]'; end if;
  select views[1] into v_first from footage_kinds where name = o.opener_kind;
  select u.source_id into v_last from uses u join footage f on f.id = u.footage_id and f.kind = o.opener_kind
    join cards c on c.id = u.card_id and c.current_version = u.version
   where u.card_id <> r.card_id and (c.status = 'posted' or (c.status = 'open' and c.step = 7)) order by u.used_at desc limit 1;
  select coalesce(jsonb_agg(to_jsonb(x) order by x.back, x.times_used, x.filmed_at desc, x.footage), '[]') into v from (
    select f.id footage, f.source_id source, s.path, s.content_hash, s.origin, f.start_s, f.end_s, f.view, f.label, f.filmed_at, f.details,
           (coalesce(f.view, '') is distinct from coalesce(v_first, f.view, ''))::int back,
           (select count(distinct u.card_id) from uses u join cards c on c.id = u.card_id
             where u.footage_id = f.id and u.card_id <> r.card_id and c.status not in ('dropped', 'shelved')) times_used
      from footage f join sources s on s.id = f.source_id
     where f.kind = o.opener_kind and f.filmed_at > clock_timestamp() - make_interval(days => o.opener_days)
       and (p_latest or f.source_id is distinct from v_last)
       and (not p_latest or f.filmed_at::date = (select max(l.filmed_at::date) from footage l where l.kind = o.opener_kind))) x;
  if v = '[]' and not exists (select 1 from events where type = 'footage.needed' and created_at > clock_timestamp() - interval '1 day') then
    perform emit('footage.needed', r.source_id, null, null, jsonb_build_object('card', r.card_id, 'kind', o.opener_kind, 'reason', o.opener_missing));
  end if;
  return v;
end $$;

-- p_rows: [{kind, start, end, label, view, details}]. They take the place of the unlabelled row intake made.
-- p_dated: did the camera write the day? If not, footage of a kind whose day matters has no date until the admin gives it.
CREATE OR REPLACE FUNCTION cards.save_labels(p_source bigint, p_rows jsonb, p_dated boolean) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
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
    if not p_dated and exists (select 1 from footage_kinds k where k.name = x ->> 'kind' and k.dated) then
      update footage set filmed_at = null where id = v_id;
    end if;
    n := n + 1;
  end loop;
  update sources set labeled_at = clock_timestamp() where id = p_source;
  return n;
end $$;

-- The admin's word for the day a video was filmed, for everything in it.
CREATE OR REPLACE FUNCTION cards.set_filmed(p_footage bigint, p_day date) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare n int;
begin
  perform owner_via();
  update footage set filmed_at = p_day + time '12:00', details = details || jsonb_build_object('filmed_on', p_day)
   where source_id = (select source_id from footage where id = p_footage);
  get diagnostics n = row_count;
  if n = 0 then perform refuse('no_such_footage', format('There is no footage %s', p_footage)); end if;
  return n;
end $$;

CREATE OR REPLACE FUNCTION cards.set_transcript(p_source bigint, p_path text) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  update sources set transcript_path = p_path where id = p_source
$$;
