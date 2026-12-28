-- The admin's decisions. Applied at every setup (ADR-0012).

-- The admin's decision on a clip that is ready: approve, redo or drop. A drop also closes a shelved card.
CREATE OR REPLACE FUNCTION cards.decide(p_card bigint, p_version integer, p_result text, p_scope text DEFAULT NULL::text, p_proof jsonb DEFAULT '{}'::jsonb, p_reason text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; v_via text; v_id bigint; r jsonb;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if p_result is distinct from 'drop' then
    if p_result = 'stuck' then perform refuse('bad_result', 'Use hold to keep a clip waiting'); end if;
    r := do_punch(c, p_version, 6, 'admin', v_via, null, p_result, p_scope, p_proof, p_reason);
    if p_result = 'redo' and not coalesce(p_proof, '{}') ? 'rules' then                                    -- the admin's words, kept for the Strategist (ADR-0015)
      perform add_feedback('redo', p_reason, v_via, c.id, p_version, (r ->> 'punch')::bigint);
    end if;
    return r;
  end if;
  if c.status in ('dropped', 'shelved', 'posted') then
    perform refuse('card_closed', format('Card #%s is closed (%s)', c.id, c.status));
  end if;
  if p_version is distinct from c.current_version then
    perform refuse('old_version', format('Card #%s is on v%s, not v%s', c.id, c.current_version, p_version));
  end if;
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card');
  end if;
  v_id := set_dropped(c, 'admin', v_via, null, p_reason);
  perform add_feedback('drop', p_reason, v_via, c.id, c.current_version, v_id);
  return jsonb_build_object('result', 'drop', 'punch', v_id, 'card', c.id, 'version', c.current_version, 'step', c.step);
end $$;

-- The admin's answer to a stuck card. When the Producer failed while deciding about the card, the decision goes back to the Producer.
CREATE OR REPLACE FUNCTION cards.resolve(p_card bigint, p_note text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; v_via text; v_reason text;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if c.status <> 'stuck' then perform refuse('not_stuck', format('Card #%s is not stuck', c.id)); end if;
  perform need_text(p_note, 'answer or note');
  if c.redo_limit_hit and c.stuck_owner = 'producer' then
    perform refuse('not_waiting', 'The Producer decides this one. You can drop it instead');
  end if;
  update questions set answer = p_note, answered_by = 'admin', answered_at = clock_timestamp()
   where card_id = c.id and answer is null;
  if c.redo_limit_hit then
    select reason into v_reason from punches where card_id = c.id and version = c.current_version and result = 'stuck'
       and proof ? 'wanted_scope' order by id desc limit 1;
    update cards set stuck_owner = 'producer', stuck_reason = v_reason where id = c.id;
  else
    update cards set status = 'open', stuck_owner = null, stuck_reason = null where id = c.id;
  end if;
  perform emit('card.resolved', c.source_id, c.id, c.current_version,
               jsonb_build_object('step', c.step, 'by', 'admin', 'via', v_via, 'note', p_note));
  return jsonb_build_object('result', 'resolved', 'card', c.id, 'version', c.current_version, 'step', c.step);
end $$;

CREATE OR REPLACE FUNCTION cards.save_brief(p_goal text, p_look_for text DEFAULT ''::text, p_avoid text DEFAULT ''::text, p_tone text DEFAULT ''::text, p_must_have text DEFAULT ''::text) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare v_id bigint;
begin
  perform owner_via();
  perform need_text(p_goal, 'Goal');
  insert into briefs (goal, look_for, avoid, tone, must_have)
  values (p_goal, coalesce(p_look_for, ''), coalesce(p_avoid, ''), coalesce(p_tone, ''), coalesce(p_must_have, ''))
  returning id into v_id;
  perform emit('brief.saved', null, null, null, jsonb_build_object('brief', v_id));
  return v_id;
end $$;

CREATE OR REPLACE FUNCTION cards.set_dropped(c cards.cards, p_actor text, p_via text, p_run bigint, p_reason text) RETURNS bigint
    LANGUAGE plpgsql
    AS $$
declare v_id bigint;
begin
  perform need_text(p_reason, 'reason');
  insert into punches (card_id, version, step, actor, via, result, proof, reason, run_id)
  values (c.id, c.current_version, c.step, p_actor, p_via, 'drop',
          jsonb_build_object('before', jsonb_build_object('status', c.status, 'stuck_owner', c.stuck_owner,
            'stuck_reason', c.stuck_reason, 'redo_limit_hit', c.redo_limit_hit)), p_reason, p_run) returning id into v_id;
  update cards set status = 'dropped', stuck_owner = null, stuck_reason = null, redo_limit_hit = false where id = c.id;
  perform emit('clip.dropped', c.source_id, c.id, c.current_version,
               jsonb_build_object('reason', p_reason, 'by', p_actor));
  return v_id;
end $$;

-- Takes back the admin's last decision on a card. A card that another took over from stays dropped, or its moment would be made twice.
CREATE OR REPLACE FUNCTION cards.undo(p_card bigint, p_reason text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'cards', 'pg_temp'
    AS $$
declare c cards; v_via text; p punches; v_kind text; b jsonb;
begin
  v_via := owner_via();
  c := lock_card(p_card);
  if exists (select 1 from posts where card_id = c.id) then
    perform refuse('sending_started', 'The Publisher has started sending this card, so it cannot be undone');
  end if;
  if c.status = 'shelved' then perform refuse('nothing_to_undo', format('Card #%s is on the shelf. Use bring-back', c.id)); end if;
  if exists (select 1 from cards where replaces = c.id) then
    perform refuse('already_replaced', format('Card #%s was replaced by card #%s', c.id, (select id from cards where replaces = c.id)));
  end if;
  v_kind := case when c.status = 'dropped' then 'drop' when c.status = 'held' then 'hold'
                 when c.step = 7 then 'pass' end;
  if v_kind is null then perform refuse('nothing_to_undo', format('Card #%s has no decision to undo', c.id)); end if;
  select * into p from punches x where x.card_id = c.id and x.version = c.current_version and x.result = v_kind
     and (v_kind = 'drop' or x.step = 6) and not exists (select 1 from reversals v where v.punch_id = x.id)
   order by x.id desc limit 1;
  insert into reversals (punch_id, actor, via, reason) values (p.id, 'admin', v_via, p_reason);
  b := case when v_kind = 'drop' then p.proof -> 'before' else '{"status": "open"}' end;
  update cards set step = p.step, status = b ->> 'status', stuck_owner = b ->> 'stuck_owner',
         stuck_reason = b ->> 'stuck_reason', redo_limit_hit = coalesce((b ->> 'redo_limit_hit')::boolean, false)
   where id = c.id;
  perform emit('decision.undone', c.source_id, c.id, c.current_version,
               jsonb_build_object('undone', v_kind, 'punch', p.id, 'step', p.step, 'reason', p_reason));
  return jsonb_build_object('result', 'undone', 'undone', v_kind, 'card', c.id, 'version', c.current_version, 'step', p.step);
end $$;
