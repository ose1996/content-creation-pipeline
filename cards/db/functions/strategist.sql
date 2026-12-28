-- The Strategist's side: the admin's words kept as said, proposals, their trial and the admin's decision. Applied at every setup
-- (ADR-0012). How the system learns: ADR-0015.

-- Keeps what the admin said and wakes the Strategist. Not granted to anyone: decide, note_rule and the proposal answers call it.
CREATE OR REPLACE FUNCTION cards.add_feedback(p_kind text, p_words text, p_via text, p_card bigint DEFAULT NULL::bigint, p_version integer DEFAULT NULL::integer, p_punch bigint DEFAULT NULL::bigint, p_proposal bigint DEFAULT NULL::bigint) RETURNS bigint
    LANGUAGE plpgsql
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_id bigint;
begin
  if nullif(btrim(coalesce(p_words, '')), '') is null then return null; end if;
  insert into feedback (kind, words, card_id, version, punch_id, proposal_id, via)
  values (p_kind, p_words, p_card, p_version, p_punch, p_proposal, p_via) returning id into v_id;
  perform emit('feedback.received', null, p_card, p_version, jsonb_build_object('feedback', v_id, 'kind', p_kind));
  return v_id;
end $$;

-- A rule the admin states on its own, not about one clip.
CREATE OR REPLACE FUNCTION cards.note_rule(p_words text) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_via text;
begin
  v_via := owner_via();
  perform need_text(p_words, 'words');
  return add_feedback('rule', p_words, v_via);
end $$;

-- Posts whose views were read about a week after they went up, the first such reading of each (ADR-0018). Not granted to anyone.
CREATE OR REPLACE FUNCTION cards.week_old_posts() RETURNS TABLE(clip text, platform text, posted_at timestamptz, type text, about text, views numeric, read_on date)
    LANGUAGE sql STABLE
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  select distinct on (p.id) coalesce('card ' || p.card_id, 'posted ' || to_char(p.posted_at at time zone 'UTC', 'YYYY-MM-DD HH24')), p.platform,
         p.posted_at, c.type, coalesce(c.label, nullif(p.title, ''), left(p.caption, 120)), (r.numbers ->> 'views')::numeric, r.day
    from published p join results r on r.published_id = p.id left join cards c on c.id = p.card_id
   where r.day - p.posted_at::date between 7 and 9 and r.numbers ->> 'views' is not null
   order by p.id, r.day
$$;

-- The same posts as the agents get them, with the platform their clip was made for (ADR-0021). Not granted to anyone.
CREATE OR REPLACE FUNCTION cards.posts_a_week_on() RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  select coalesce(jsonb_agg(to_jsonb(w) || jsonb_build_object('made_for', (select c.plan ->> 'made_for' from cards c where 'card ' || c.id = w.clip))
                            order by w.posted_at), '[]') from week_old_posts() w
$$;

-- Whether a clip still waits for its platform: new, not edited yet, and not tried twice already. Not granted to anyone.
CREATE OR REPLACE FUNCTION cards.platform_open(c cards.cards) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'cards', 'pg_temp'
    AS $$
  select c.status = 'open' and c.step = 3 and c.current_version = 1 and not c.plan ? 'made_for'
     and (select count(*) from runs where card_id = c.id and pass = 'platform' and exit_status in ('ok', 'crashed', 'timeout', 'interrupted')) < 2
$$;

-- The one platform a clip is made for, and how the edit should suit it. It is posted on every platform all the same (ADR-0021).
CREATE OR REPLACE FUNCTION cards.choose_platform(p_token text, p_platform text, p_why text, p_how text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; c cards;
begin
  r := run_for(p_token);
  if r.agent <> 'strategist' or r.pass is distinct from 'platform' then perform refuse('wrong_actor', 'Only the Strategist chooses the platform'); end if;
  c := lock_card(r.card_id);
  if p_platform is null or p_platform not in ('tiktok', 'youtube', 'instagram', 'facebook') then
    perform refuse('bad_proof', format('Unknown platform "%s"', p_platform));
  end if;
  perform need_text(p_why, 'why');
  perform need_text(p_how, 'how');
  if not platform_open(c) then perform refuse('step_closed', format('Card #%s no longer waits for its platform', c.id)); end if;
  update cards set plan = plan || jsonb_build_object('made_for', p_platform, 'made_for_why', p_why, 'made_for_how', p_how) where id = c.id;
end $$;

-- Asks the Strategist to look at the post times once enough new clips are a week old. One question at a time.
CREATE OR REPLACE FUNCTION cards.review_timing(p_clips integer DEFAULT 40) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_last date; n int;
begin
  if exists (select 1 from feedback where kind = 'timing' and run_id is null) then return null; end if;
  select max(created_at)::date into v_last from feedback where kind = 'timing';
  select count(distinct clip) into n from week_old_posts() where v_last is null or read_on > v_last;
  if n < p_clips then return null; end if;
  return add_feedback('timing', format('%s more clips have been up for a week. Which times and days did what kind of clip do well at, and did clips do better on the platform they were made for?', n), 'system');
end $$;

-- The Strategist's answer, once per run: a proposal or no change. Either way it has read all the feedback that was waiting.
CREATE OR REPLACE FUNCTION cards.strategist_answer(p_token text, p_why text, p_feedback jsonb, p_skill text DEFAULT NULL::text, p_old text DEFAULT NULL::text, p_new text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; v_id bigint; p_covers bigint[];
begin
  r := run_for(p_token);
  p_covers := array(select jsonb_array_elements_text(coalesce(p_feedback, '[]'))::bigint);
  if r.agent <> 'strategist' then perform refuse('wrong_actor', 'This is for the Strategist'); end if;
  if exists (select 1 from feedback where run_id = r.id) then perform refuse('step_closed', 'This run already answered'); end if;
  perform need_text(p_why, 'why');
  if coalesce(cardinality(p_covers), 0) = 0 or exists (select 1 from unnest(p_covers) x where x not in (select id from feedback where run_id is null)) then
    perform refuse('bad_proof', 'Name the waiting feedback this answers');
  end if;
  update feedback set run_id = r.id where run_id is null;
  if p_skill is null then
    insert into messages (kind, reason) values ('alert', 'The Strategist proposes no skill change: ' || p_why);
    return jsonb_build_object('result', 'no_change');
  end if;
  if nullif(btrim(coalesce(p_new, '')), '') is null or p_old = p_new then
    perform refuse('bad_proof', 'A proposal changes the wording');
  end if;
  insert into proposals (run_id, skill, old_text, new_text, why, covers) values (r.id, p_skill, coalesce(p_old, ''), p_new, p_why, p_covers)
  returning id into v_id;
  perform emit('proposal.made', null, null, null, jsonb_build_object('proposal', v_id));
  return jsonb_build_object('result', 'proposal', 'proposal', v_id);
end $$;

-- What a trial needs: the proposal, the clips behind its feedback, and a few approved clips that had nothing to do with it.
CREATE OR REPLACE FUNCTION cards.trial_context(p_token text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; p proposals;
begin
  r := run_for(p_token);
  if r.agent <> 'trial' then perform refuse('wrong_actor', 'This is for a trial'); end if;
  select x.* into p from proposals x join events e on x.id = (e.payload ->> 'proposal')::bigint where e.id = r.event_id;
  return jsonb_build_object('proposal', to_jsonb(p), 'limit_usd', (select proposal_usd from settings),
    -- each with the admin's words and the version those words were about
    'feedback', (select coalesce(jsonb_agg(jsonb_build_object('card', f.card_id, 'version', f.version, 'kind', f.kind, 'words', f.words,
                   'scope', (select scope from punches where id = f.punch_id)) order by f.id), '[]')
                   from feedback f where f.id = any (p.covers) and f.card_id is not null),
    'others', (select coalesce(jsonb_agg(jsonb_build_object('card', y.card_id, 'version', y.version) order by y.id desc), '[]') from (
                 select * from (select distinct on (k.card_id) k.card_id, k.version, k.id from punches k
                                 where k.step = 6 and k.actor = 'admin' and k.result = 'pass'
                                   and k.card_id not in (select card_id from feedback where id = any (p.covers) and card_id is not null)
                                 order by k.card_id, k.id desc) x order by x.id desc limit 3) y));
end $$;

CREATE OR REPLACE FUNCTION cards.trial_done(p_token text, p_trial jsonb, p_cost numeric) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare r runs; v_id bigint; v_msg bigint;
begin
  r := run_for(p_token);
  if r.agent <> 'trial' then perform refuse('wrong_actor', 'This is for a trial'); end if;
  select (payload ->> 'proposal')::bigint into v_id from events where id = r.event_id;
  update proposals set state = 'tried', trial = p_trial, cost_usd = p_cost where id = v_id and state = 'trying';
  if not found then perform refuse('step_closed', 'This proposal was already tried'); end if;
  insert into messages (kind, proposal_id) values ('proposal', v_id) returning id into v_msg;
  perform emit('proposal.tried', null, null, null, jsonb_build_object('proposal', v_id));
  return v_msg;
end $$;

-- The admin's yes or no, with words if any. Words are feedback for the Strategist's next run.
CREATE OR REPLACE FUNCTION cards.decide_proposal(p_proposal bigint, p_yes boolean, p_words text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_via text; p proposals;
begin
  v_via := owner_via();
  select * into p from proposals where id = p_proposal for update;
  if p.id is null then perform refuse('no_proposal', 'There is no such proposal'); end if;
  if p.state <> 'tried' then perform refuse('step_closed', format('Proposal #%s is %s', p.id, p.state)); end if;
  update proposals set state = case when p_yes then 'accepted' else 'declined' end, decided_at = clock_timestamp() where id = p.id;
  perform add_feedback('reply', p_words, v_via, null, null, null, p.id);
  if exists (select 1 from feedback where run_id is null) then           -- feedback that came while this one was waiting
    perform emit('feedback.received', null, null, null, jsonb_build_object('after_proposal', p.id));
  end if;
  return jsonb_build_object('result', case when p_yes then 'accepted' else 'declined' end, 'proposal', p.id);
end $$;

-- Words about a proposal, with or without a decision. They wait for the Strategist's next run.
CREATE OR REPLACE FUNCTION cards.reply_to_proposal(p_proposal bigint, p_words text) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_via text;
begin
  v_via := owner_via();
  perform need_text(p_words, 'words');
  if not exists (select 1 from proposals where id = p_proposal) then perform refuse('no_proposal', 'There is no such proposal'); end if;
  return add_feedback('reply', p_words, v_via, null, null, null, p_proposal);
end $$;

-- After a change was applied: the admin asks to go back to the version before it.
CREATE OR REPLACE FUNCTION cards.roll_back(p_proposal bigint) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_via text;
begin
  v_via := owner_via();
  update proposals set state = 'rollback_asked', decided_at = clock_timestamp() where id = p_proposal and state = 'applied';
  if not found then perform refuse('step_closed', format('Proposal #%s is not an applied change', p_proposal)); end if;
  return jsonb_build_object('result', 'rollback_asked', 'proposal', p_proposal);
end $$;

-- The listener wrote the skill file: the new version, or the old one back.
CREATE OR REPLACE FUNCTION cards.skill_written(p_proposal bigint, p_before text, p_after text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
begin
  update proposals set state = case state when 'accepted' then 'applied' else 'rolled_back' end,
         applied_at = case state when 'accepted' then clock_timestamp() else applied_at end,
         version_before = coalesce(version_before, p_before), version_after = coalesce(version_after, p_after)
   where id = p_proposal and state in ('accepted', 'rollback_asked');
  if not found then perform refuse('step_closed', 'Nothing to write for that proposal'); end if;
end $$;

-- Did redos rise after a change? Offered once: the admin decides whether to roll back.
CREATE OR REPLACE FUNCTION cards.offer_rollbacks() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare p proposals; v_after numeric; v_before numeric; n int := 0; v_count int;
begin
  for p in select * from proposals where state = 'applied' and rollback_offered_at is null and skill <> 'posting-times' for update loop
    select count(*), avg((result = 'redo')::int) into v_count, v_after from (
      select result from punches where step = 6 and actor = 'admin' and result in ('pass', 'redo') and not proof ? 'rules' and created_at > p.applied_at
       order by id limit 5) x;
    select avg((result = 'redo')::int) into v_before from (
      select result from punches where step = 6 and actor = 'admin' and result in ('pass', 'redo') and not proof ? 'rules' and created_at <= p.applied_at
       order by id desc limit 10) x;
    if v_count = 5 and v_after >= 0.6 and v_after > coalesce(v_before, 0) then
      update proposals set rollback_offered_at = clock_timestamp() where id = p.id;
      insert into messages (kind, proposal_id, reason) values ('proposal', p.id,
        format('Since this change, %s of the next 5 clips were sent back, against %s%% before it.', round(v_after * 5),
               round(coalesce(v_before, 0) * 100)));
      n := n + 1;
    end if;
  end loop;
  return n;
end $$;
