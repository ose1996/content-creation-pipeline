-- Who may read what and call which function (ADR-0008). Applied at every setup, last: everything is taken away first, so a grant
-- removed from this file is gone.

REVOKE ALL ON ALL TABLES IN SCHEMA cards FROM PUBLIC, cards_admin, cards_agent, cards_listener, cards_publisher, cards_telegram;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA cards FROM PUBLIC, cards_admin, cards_agent, cards_listener, cards_publisher, cards_telegram;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA cards FROM PUBLIC, cards_admin, cards_agent, cards_listener, cards_publisher, cards_telegram;

GRANT USAGE ON SCHEMA cards TO cards_admin, cards_agent, cards_listener, cards_publisher, cards_telegram;
GRANT SELECT ON TABLE cards.account_results, cards.arrivals, cards.briefs, cards.card_stretches, cards.card_versions,
  cards.candidates, cards.cards, cards.chores, cards.consumers, cards.deliveries, cards.dry_runs, cards.events, cards.feedback, cards.footage, cards.footage_kinds, cards.inference, cards.lines, cards.logins,
  cards.listener_status, cards.passes_done, cards.pauses, cards.posts, cards.proposals, cards.published, cards.punches, cards.questions, cards.results,
  cards.reversals, cards.role_models, cards.roles, cards.seen, cards.settings, cards.shelf, cards.sources, cards.steps, cards.tags, cards.topics, cards.uses,
  cards.verdicts, cards.video_types TO cards_admin, cards_listener, cards_publisher, cards_telegram;
GRANT SELECT (agent, brief_id, card_id, cost_usd, ended_at, event_id, exit_status, expires_at, id, log_path, model, model_used, session_id, skills, source_id, started_at, step, turns, version) ON TABLE cards.runs
  TO cards_admin, cards_listener, cards_publisher, cards_telegram;
GRANT SELECT ON TABLE cards.messages, cards.telegram_owner TO cards_admin, cards_listener, cards_telegram;
GRANT EXECUTE ON FUNCTION cards.send_approved, cards.set_filmed, cards.set_model, cards.telegram_reset, cards.telegram_send, cards.telegram_send_review, cards.telegram_ask TO cards_admin;
GRANT EXECUTE ON FUNCTION cards.add_footage, cards.add_lines, cards.add_source, cards.set_transcript TO cards_admin, cards_listener;
GRANT EXECUTE ON FUNCTION cards.current_model, cards.current_provider, cards.runs_today TO cards_admin, cards_listener, cards_publisher, cards_telegram;
GRANT EXECUTE ON FUNCTION cards.set_post_by, cards.answer_shelf, cards.bring_back, cards.decide, cards.produce, cards.resolve, cards.resume_now, cards.retry_post,
  cards.retry_source, cards.save_brief, cards.undo, cards.decide_proposal, cards.note_rule, cards.reply_to_proposal, cards.roll_back TO cards_admin, cards_telegram;
GRANT EXECUTE ON FUNCTION cards.ask, cards.find_footage, cards.find_lines, cards.opener_for, cards.pick_moment,
  cards.producer_decide, cards.producer_done, cards.second_look, cards.shelve, cards.ask_shelf, cards.see, cards.propose, cards.match_footage, cards.pass_done, cards.strategist_answer, cards.choose_platform, cards.trial_context,
  cards.trial_done TO cards_agent;
GRANT EXECUTE ON FUNCTION cards.log_inference TO cards_agent, cards_listener;
GRANT EXECUTE ON FUNCTION cards.my_job, cards.punch TO cards_agent, cards_publisher;
GRANT EXECUTE ON FUNCTION cards.beat, cards.chore_ended, cards.chore_started, cards.end_run, cards.finish_job,
  cards.label_failed, cards.note_arrival, cards.note_skills, cards.pause_work, cards.recover, cards.resume_work,
  cards.runs_to_stop, cards.save_labels, cards.save_results, cards.confirm_posts, cards.shelve_unanswered, cards.remind_post_by, cards.start_next_job, cards.start_run,
  cards.tell_admin, cards.offer_rollbacks, cards.review_timing, cards.skill_written TO cards_listener;
GRANT EXECUTE ON FUNCTION cards.clip_uploaded, cards.dry_run, cards.post_told, cards.post_held, cards.post_absent, cards.post_begin, cards.post_update TO cards_publisher;
GRANT EXECUTE ON FUNCTION cards.telegram_answer, cards.telegram_claim, cards.telegram_failed, cards.telegram_linked,
  cards.telegram_sent, cards.telegram_skip, cards.telegram_tag, cards.telegram_take, cards.telegram_wait TO cards_telegram;
GRANT EXECUTE ON FUNCTION cards.clip_people TO cards_admin, cards_agent, cards_telegram;
