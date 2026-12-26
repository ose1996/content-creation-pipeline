-- Posting and the numbers that come back (ADR-0001). Applied at every setup (ADR-0012).

-- The Publisher looked for the post and says what it searched. Only a clear absence allows another try.
CREATE OR REPLACE FUNCTION cards.post_absent(p_token text, p_card bigint, p_version integer, p_platform text, p_proof jsonb) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; v posts;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher looks posts up'); end if;
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found then perform refuse('not_sent', 'There is no such post'); end if;
  if v.state not in ('failed', 'unclear') then perform refuse('bad_result', format('This post is %s', v.state)); end if;
  perform need_text(p_proof ->> 'searched_from', 'searched_from');
  perform need_text(p_proof ->> 'searched_to', 'searched_to');
  perform need_number(p_proof, 'posts_seen');
  if need_number(p_proof, 'matches') <> 0 then perform refuse('already_sent', 'A matching post was found, so this is not absent'); end if;
  if (p_proof ->> 'searched_from')::timestamptz > v.scheduled_time or (p_proof ->> 'searched_to')::timestamptz < v.scheduled_time then
    perform refuse('bad_proof', 'The search must cover the time the post was planned for');
  end if;
  update posts set state = 'failed', absent_at = clock_timestamp(), absent_proof = p_proof where card_id = c.id and platform = p_platform;
end $$;

-- Posting is off: the Publisher keeps what it would have sent and tells the admin (ADR-0018). Never touches posts.
CREATE OR REPLACE FUNCTION cards.dry_run(p_token text, p_card bigint, p_version integer, p_posts jsonb, p_text text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher makes a dry run'); end if;
  if (select posting_enabled from settings) then perform refuse('posting_on', 'Posting is on, so this would not be a dry run'); end if;
  if p_version is distinct from c.current_version or c.status <> 'open' or c.step <> 7 or not is_passed(c.id, c.current_version, 6) then
    perform refuse('not_approved', format('Card #%s v%s is not approved', c.id, p_version));
  end if;
  if jsonb_typeof(p_posts) is distinct from 'object' or p_posts = '{}' then perform refuse('bad_proof', 'A dry run needs its posts'); end if;
  perform need_text(p_text, 'text');
  insert into dry_runs (card_id, version, posts, run_id) values (c.id, p_version, p_posts, r.id)
  on conflict (card_id, version) do update set posts = excluded.posts, run_id = excluded.run_id, created_at = clock_timestamp();
  insert into messages (kind, card_id, version, reason) values ('alert', c.id, p_version, p_text);
end $$;

-- The Publisher starts a post, only while posting is on (ADR-0001). A failed post may be sent again only within 10 minutes of a look
-- that found nothing there, so a post is never made twice.
CREATE OR REPLACE FUNCTION cards.post_begin(p_token text, p_card bigint, p_version integer, p_platform text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; a jsonb; v posts;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher sends posts'); end if;
  if not (select posting_enabled from settings) then perform refuse('posting_off', 'Posting is turned off'); end if;
  if p_version is distinct from c.current_version then perform refuse('old_version', 'This is not the current version'); end if;
  if c.status <> 'open' or c.step <> 7 or not is_passed(c.id, c.current_version, 6) then
    perform refuse('not_approved', format('Card #%s v%s is not approved', c.id, c.current_version));
  end if;
  select proof into a from punches where card_id = c.id and version = c.current_version and step = 6 and result = 'pass'
   order by id desc limit 1;
  if not a -> 'platforms' ? p_platform then perform refuse('not_approved', format('%s was not approved', p_platform)); end if;
  select * into v from posts where card_id = c.id and platform = p_platform;
  if found then
    if v.state <> 'failed' then perform refuse('already_sent', format('Card #%s already has a %s post', c.id, p_platform)); end if;
    if v.absent_at is null or v.absent_at < clock_timestamp() - interval '10 minutes' then
      perform refuse('look_first', 'Look the post up first: it may only be sent again when nothing is there');
    end if;
    update posts set state = 'sending', attempts = attempts + 1, absent_at = null, external_id = null, last_response = null,
           scheduled_time = greatest(scheduled_time, clock_timestamp()), updated_at = clock_timestamp()
     where card_id = c.id and platform = p_platform;
  else
    insert into posts (card_id, platform, version, state, copy, scheduled_time)
    values (c.id, p_platform, c.current_version, 'sending', a -> 'copy' -> p_platform, (a ->> 'post_time')::timestamptz);
  end if;
  return a || jsonb_build_object('platform', p_platform);
end $$;

CREATE OR REPLACE FUNCTION cards.post_key(p_platform text, p_url text) RETURNS text
    LANGUAGE sql IMMUTABLE
    AS $$
  select coalesce(case p_platform
    when 'youtube'   then substring(p_url from '(?:v=|shorts/|youtu\.be/|embed/)([\w-]{11})')
    when 'tiktok'    then substring(p_url from '/video/(\d+)')
    when 'instagram' then substring(p_url from '/(?:reel|reels|p|tv)/([\w-]+)')
    when 'facebook'  then substring(p_url from '(\d{8,})(?!.*\d{8,})') end, split_part(p_url, '?', 1))
$$;

CREATE OR REPLACE FUNCTION cards.post_update(p_token text, p_card bigint, p_version integer, p_platform text, p_state text, p_external_id text DEFAULT NULL::text, p_live_url text DEFAULT NULL::text, p_share_state text DEFAULT NULL::text, p_response text DEFAULT NULL::text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards; v posts;
begin
  r := run_for(p_token);
  c := lock_card(p_card);
  perform check_cover(r, c, p_version);
  if r.agent <> 'publisher' then perform refuse('wrong_actor', 'Only the Publisher updates posts'); end if;
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found then perform refuse('not_sent', 'There is no such post'); end if;
  if p_state is null or p_state not in ('unclear', 'scheduled', 'live', 'failed') then
    perform refuse('bad_result', 'A post becomes unclear, scheduled, live or failed');
  end if;
  if v.state = 'live' and p_state <> 'live' then perform refuse('already_sent', 'This post is already live'); end if;
  if p_state = 'live' and coalesce(p_live_url, v.live_url, '') !~ '^https://' then
    perform refuse('bad_proof', 'A live post needs its URL');
  end if;
  update posts set state = p_state, external_id = coalesce(p_external_id, external_id),
         live_url = coalesce(p_live_url, live_url), share_state = coalesce(p_share_state, share_state),
         last_response = coalesce(p_response, last_response), updated_at = clock_timestamp()
   where card_id = c.id and platform = p_platform;
end $$;

CREATE OR REPLACE FUNCTION cards.retry_post(p_card bigint, p_platform text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; v posts;
begin
  perform owner_via();
  c := lock_card(p_card);
  select * into v from posts where card_id = c.id and platform = p_platform;
  if not found or v.state <> 'failed' then
    perform refuse('not_failed', case when v.state = 'unclear' then 'It is unclear whether this was posted. It is never sent again blindly'
                                      else format('Card #%s has no failed %s post', c.id, p_platform) end);
  end if;
  perform emit('post.retry', c.source_id, c.id, c.current_version, jsonb_build_object('platform', p_platform));
end $$;

-- p_rows: [{url, title, caption, posted_at, duration_s, numbers: {...}}]. Running totals, so one snapshot a day is kept.
CREATE OR REPLACE FUNCTION cards.save_results(p_platform text, p_rows jsonb, p_account jsonb DEFAULT NULL::jsonb) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare x jsonb; v_id bigint; n int := 0;
begin
  for x in select * from jsonb_array_elements(p_rows) loop
    perform need_text(x ->> 'url', 'url');
    insert into published (platform, key, url, title, caption, posted_at, duration_s)
    values (p_platform, post_key(p_platform, x ->> 'url'), split_part(x ->> 'url', '?utm', 1), x ->> 'title', x ->> 'caption',
            (x ->> 'posted_at')::timestamptz, (x ->> 'duration_s')::numeric)
    on conflict (platform, key) do update set title = coalesce(excluded.title, published.title),
      caption = coalesce(excluded.caption, published.caption), posted_at = coalesce(excluded.posted_at, published.posted_at),
      duration_s = coalesce(excluded.duration_s, published.duration_s)
    returning id into v_id;
    insert into results (published_id, day, numbers) values (v_id, current_date, coalesce(x -> 'numbers', '{}'))
    on conflict (published_id, day) do update set numbers = excluded.numbers, taken_at = clock_timestamp();
    n := n + 1;
  end loop;
  if p_account is not null then
    insert into account_results (platform, day, numbers) values (p_platform, current_date, p_account)
    on conflict (platform, day) do update set numbers = excluded.numbers, taken_at = clock_timestamp();
  end if;
  return n;
end $$;
