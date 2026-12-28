"""cards: the punch card from the terminal.

The admin's commands use the cards_admin login. The agent commands (job, pick, shelve, done, punch, ask, decide) need a run token in
CARDS_TOKEN and use the cards_agent login, which can do nothing without one.
"""
import argparse
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from cards.agents import publisher
from cards.creator import pack, profile, slots
from cards.db import backup, server
from cards.media import media
from cards.runtime import chores, launcher, service

ROOT = media.ROOT
STUDIO = media.STUDIO
NODE = "22.14.0"
MIN_FREE_GB = 15
BRIEF = {"goal": "goal", "look for": "look_for", "avoid": "avoid", "tone": "tone", "must-have": "must_have", "must have": "must_have"}


def admin():
    return server.connect("cards_admin", row_factory=dict_row)


def when(t) -> str:
    return t.astimezone().strftime("%a %b %-d, %-I:%M %p") if t else "no time yet"


def clock(s) -> str:
    return f"{int(s) // 60}:{int(s) % 60:02d}"


def a_time(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text).astimezone()
    except ValueError:
        raise argparse.ArgumentTypeError('use a time like "2026-12-26 19:00"') from None


# ---------------------------------------------------------------- reading

def board(con) -> list[tuple]:
    rows = con.execute("""
        select c.*, s.name step_name, s.actor, v.proposed_time, v.critic_not_satisfied,
          (select q.at_s from questions q where q.card_id = c.id and q.answer is null order by q.id desc limit 1) at_s,
          (select p.proof ->> 'post_time' from punches p where p.card_id = c.id and p.version = c.current_version
             and p.step = 6 and p.result = 'pass' order by p.id desc limit 1) post_time,
          (select string_agg(p.platform, ', ' order by p.platform) from posts p where p.card_id = c.id and p.state = 'live') live,
          (select p.reason from punches p where p.card_id = c.id and p.result in ('drop', 'shelve') order by p.id desc limit 1) dropped,
          (select h.id from shelf h where h.card_id = c.id and h.state = 'shelved' order by h.id desc limit 1) shelf,
          (select p.reason from punches p where p.card_id = c.id and p.version = c.current_version and p.result = 'no_review' limit 1) no_review,
          (select p.proof -> 'handover' -> 'facts' from punches p where p.card_id = c.id and p.version = c.current_version
             and p.step = 3 and p.result = 'pass' order by p.id desc limit 1) facts
        from cards c join steps s using (step)
        join card_versions v on v.card_id = c.id and v.version = c.current_version order by c.id""").fetchall()
    out = []
    for c in rows:
        note = f"{c['step'] - 1} of 7, {c['actor'].capitalize()}"
        group = "Working"
        if c["status"] == "stuck":
            group = "Needs you" if c["stuck_owner"] == "admin" else "Stuck"
            note = c["stuck_reason"]
            if c["stuck_owner"] == "admin":
                note += f" (at {clock(c['at_s'])})" if c["at_s"] is not None else ""
            else:
                note += f" ({c['stuck_owner']})"
        elif c["status"] == "held":
            group, note = "On hold", "Waiting for you"
        elif c["status"] == "dropped":
            group, note = "Dropped", c["dropped"]
        elif c["status"] == "shelved":
            group, note = "Shelf", f"{c['dropped']}. Bring it back: cards bring-back {c['shelf']}"
        elif c["status"] == "posted":
            group, note = "Posted", c["live"]
        elif c["step"] == 6:
            group, note = "Ready", f"Planned {when(c['proposed_time'])}"
            if c["critic_not_satisfied"]:
                note += f". Critic would send it back: {c['critic_not_satisfied']}"
            if c["no_review"]:
                note += ". No Critic note: it failed twice"
            if c["facts"]:
                note += f". Confirm {len(c['facts'])} fact(s) first: cards show {c['id']}"
        elif c["step"] == 7:
            group, note = "Approved", f"Posts {when(datetime.fromisoformat(c['post_time']))}"
        out.append((group, c, note))
    order = ["Needs you", "Ready", "On hold", "Approved", "Working", "Stuck", "Posted", "Shelf", "Dropped"]
    return sorted(out, key=lambda r: (order.index(r[0]), r[1]["id"]))


def alerts(con) -> list[tuple[str, str]]:
    """What holds work up, or needs the admin, without belonging to one card."""
    out = []
    if con.execute("select count(*) n from briefs").fetchone()["n"] == 0:
        out.append(("Needs you", "There is no brief, so nothing starts. Save one: cards brief FILE"))
    for p in con.execute("select * from pauses where ended_at is null order by id"):
        who = {"disk": "The Editor waits", "model": f"Roles on {p['model']} wait"}.get(p["kind"], "All agents wait")
        out.append(("Needs you" if p["kind"] in ("signed_out", "model") else "Paused",
                    f"{who}: {p['reason']}. Next try {when(p['retry_at'])}, or now: cards resume"))
    runs = con.execute("select runs_today() n, daily_runs from settings").fetchone()
    if runs["n"] >= runs["daily_runs"]:
        out.append(("Paused", f"All {runs['daily_runs']} agent runs of today are used. Work goes on after midnight"))
    for e in con.execute("""select distinct on (type, payload ->> 'reason') * from events where card_id is null and source_id is null
                              and type = 'needs.admin' and created_at > now() - interval '1 day' order by type, payload ->> 'reason', id desc"""):
        out.append(("Needs you", f"{e['payload']['reason']} ({when(e['created_at'])})"))
    for f in con.execute("""select f.id, f.kind, f.filmed_at, f.details, coalesce(s.origin ->> 'photo', regexp_replace(s.path, '.*/', '')) as name from footage f
                              join sources s on s.id = f.source_id where not f.details ? 'unlabelled'
                               and (f.details ? 'question' or (f.filmed_at is null and f.kind in (select name from footage_kinds where dated)))
                             order by f.id"""):
        if "question" in f["details"]:
            out.append(("Needs you", f"{f['name']}: {f['details']['question']} Answer: cards label {f['id']} \"...\""))
        if "question" not in f["details"] and not f["filmed_at"]:
            out.append(("Needs you", f"{f['name']}: when was this? The camera wrote no date. Answer: cards filmed {f['id']} 2026-12-06"))
    e = con.execute("""select * from events where type = 'footage.needed' and not exists (select 1 from footage f where f.kind = events.payload ->> 'kind'
                         and f.added_at > events.created_at) order by id desc limit 1""").fetchone()
    if e:
        out.append(("Needs you", e["payload"]["reason"]))
    return out


def cmd_status(a) -> None:
    with admin() as con:
        rows = board(con)
        told = alerts(con)
        sources = con.execute("select * from sources where failed_reason is not null or producer_done_at is null order by id").fetchall()
        shelf = con.execute("select count(*) n from shelf where state = 'shelved' and card_id is null").fetchone()["n"]
    if not rows and not sources and not told:
        print("No cards yet")
    for group, note in told:
        print(f"{group:<12} {note}")
    for s in sources:
        group, note = ("Needs you", f"{s['failed_reason']}. Try again: cards retry {s['id']}") if s["failed_reason"] else ("Received", "Producer is next")
        print(f"{group:<12} source {s['id']}: {Path(s['path']).name}  {note}")
    for group, c, note in rows:
        print(f"{group:<12} #{c['id']:<4}{c['label'][:20]:<21} v{c['current_version']:<3} {note}")
    if shelf:
        print(f"{'Shelf':<12} {shelf} more moment(s) set aside. See: cards shelf")


def cmd_show(a) -> None:
    with admin() as con:
        row = next((r for r in board(con) if r[1]["id"] == a.card), None)
        if not row:
            raise SystemExit(f"There is no card #{a.card}")
        group, c, note = row
        v = con.execute("select * from card_versions where card_id = %s and version = %s", [a.card, c["current_version"]]).fetchone()
        print(f"#{c['id']} {c['label']}  v{c['current_version']}  {group}: {note}")
        print(f"Point   {c['point']}\nSource  {c['source_id']}, {clock(c['start_s'])} to {clock(c['end_s'])}; brief {c['brief_id']}")
        print(f"Clip    {v['clip_path'] or 'not made yet'}\nTime    {when(v['proposed_time'])}")
        for platform, copy in (v["copy"] or {}).items():
            print(f"{platform.capitalize():<10}{copy['title']}\n          {copy['caption']} {' '.join(copy['hashtags'])}")
        if d := con.execute("select posts from dry_runs where card_id = %s and version = %s", [a.card, c["current_version"]]).fetchone():
            print("\n" + publisher.told(d["posts"], str(slots.zone())))
        if c["facts"]:
            print("\nFacts: confirm each of these before you approve")
            for f in c["facts"]:
                print(f"  {clock(f['at'])}  {f['fact']} ({f['said_or_shown']})")
        first = con.execute("""select proof -> 'opening' o from punches where card_id = %s and version = %s and step = 5 and proof ? 'opening'
                               order by id desc limit 1""", [a.card, c["current_version"]]).fetchone()
        if first:
            o = first["o"]
            print("\nFirst 15 seconds, the Critic's view: " + ("a stranger stays" if o["stranger"] == "stays"
                                                               else f"a stranger scrolls away at {o['at_seconds']:g} s") + f". {o['why']}")
        print("\nHistory")
        used = con.execute("""select u.*, s.path, f.label from uses u join sources s on s.id = u.source_id left join footage f on f.id = u.footage_id
                              where u.card_id = %s and u.version = %s and u.how = 'picture' order by u.used_at, u.start_s""",
                           [a.card, c["current_version"]]).fetchall()
        for u in used:
            print(f"Shows   {Path(u['path']).name} {u['start_s']} to {u['end_s']} s" + (f", {u['label']}" if u["label"] else ""))
        for p in con.execute("""select p.*, s.name, r.created_at undone from punches p join steps s using (step)
                                left join reversals r on r.punch_id = p.id where card_id = %s order by p.id""", [a.card]):
            result = p["result"].replace("_", " ") + (f" ({p['scope']})" if p["scope"] else "")
            extra = "carried forward" if p["carried_from"] else (p["reason"] or "")
            print(f"  v{p['version']} {p['step']} {p['name']:<14}{p['actor']:<10}{result:<14}{when(p['created_at'])}  {extra}"
                  + ("  [undone]" if p["undone"] else ""))
        for q in con.execute("select * from questions where card_id = %s order by id", [a.card]):
            print(f"  Question: {q['question']}  Answer: {q['answer'] or 'waiting for you'}")


def cmd_legend(a) -> None:
    with admin() as con:
        for s in con.execute("select * from steps order by step"):
            print(f"{s['step']}  {s['name']:<15}{s['actor']:<11}{s['proof']}")


# ---------------------------------------------------------------- the admin's decisions

def decide(a, result, scope=None, proof=None, reason=None) -> None:
    with admin() as con:
        version = a.version
        if version is None:  # typed without a version: the one that is current as the command runs
            row = con.execute("select current_version from cards where id = %s", [a.card]).fetchone()
            version = row and row["current_version"]
        r = con.execute("select decide(%s, %s, %s, %s, %s, %s) r", [a.card, version, result, scope, Jsonb(proof or {}), reason]).fetchone()["r"]
    print({"pass": "Approved", "hold": "On hold", "drop": "Dropped", "redo": "Sent back"}[r["result"]]
          + f": card #{r['card']} v{version}" + (f". Now on v{r['version']}" if r["result"] == "redo" else ""))


def cmd_approve(a) -> None:
    proof = {}
    if a.time:
        proof["post_time"] = a.time.isoformat()
    else:
        with admin() as con:
            row = con.execute("select current_version v from cards where id = %s", [a.card]).fetchone()
            if row and (slot := slots.for_card(con, a.card, a.version or row["v"])):
                proof["post_time"] = slot.isoformat()
    if a.platform:
        proof["platforms"] = sorted(set(a.platform))
    decide(a, "pass", proof=proof)


def cmd_hold(a) -> None:
    decide(a, "hold", reason=a.reason)


def cmd_drop(a) -> None:
    decide(a, "drop", reason=a.reason)


def cmd_redo(a) -> None:
    decide(a, "redo", scope=a.scope, reason=a.reason)


def cmd_rule(a) -> None:
    with admin() as con:
        con.execute("select note_rule(%s)", [a.words])
    print("Kept for the Strategist, exactly as written")


def cmd_proposals(a) -> None:
    with admin() as con:
        rows = con.execute("select id, skill, state, cost_usd, why, created_at from proposals order by id desc limit 20").fetchall()
    for p in rows:
        print(f"#{p['id']:<4} {p['state']:<15} {p['skill']:<22} ${p['cost_usd'] or 0:<6.2f} {p['why'][:70]}")
    if not rows:
        print("No skill changes proposed yet")


def cmd_proposal(a) -> None:
    with admin() as con:
        if a.answer is None:
            p = con.execute("select * from proposals where id = %s", [a.proposal]).fetchone()
            if not p:
                raise SystemExit(f"There is no proposal #{a.proposal}")
            print(f"#{p['id']} to {p['skill']}: {p['state']}\nWhy: {p['why']}\n\nWas:\n{p['old_text'] or '(added at the end)'}\n\nNow:\n{p['new_text']}")
            for c in (p["trial"] or {}).get("clips", []):
                print(f"\n#{c['card']} ({c['why']}): before {(c.get('old') or {}).get('link')}, after {(c.get('new') or {}).get('link')}")
            return
        if a.answer == "rollback":
            con.execute("select roll_back(%s)", [a.proposal])
        else:
            con.execute("select decide_proposal(%s, %s, %s)", [a.proposal, a.answer == "yes", a.words])
        if a.words and a.answer == "rollback":
            con.execute("select reply_to_proposal(%s, %s)", [a.proposal, a.words])
    print({"yes": "Accepted: the listener writes it into the skill and keeps the old version", "no": "Turned down",
           "rollback": "The listener puts the old version back"}[a.answer])


def cmd_undo(a) -> None:
    with admin() as con:
        r = con.execute("select undo(%s, %s) r", [a.card, a.reason]).fetchone()["r"]
    print(f"Undone: the {'approval' if r['undone'] == 'pass' else r['undone']} of card #{r['card']}. It is back at step {r['step']}")


def cmd_resolve(a) -> None:
    with admin() as con:
        r = con.execute("select resolve(%s, %s) r", [a.card, a.note]).fetchone()["r"]
    print(f"Card #{r['card']} is moving again at step {r['step']}")


def cmd_retry(a) -> None:
    with admin() as con:
        con.execute("select retry_source(%s)", [a.source])
    print(f"Source {a.source} is back with the Producer")


def cmd_shelf(a) -> None:
    with admin() as con:
        rows = con.execute("select h.*, s.path from shelf h join sources s on s.id = h.source_id where h.state = any(%s) order by h.id",
                           [["shelved", "dropped"] if a.dropped else ["shelved"]]).fetchall()
    if not rows:
        print("The shelf is empty")
    for h in rows:
        print(f"{h['id']:<4} {h['label']}  ({'card #' + str(h['card_id']) + ', ' if h['card_id'] else ''}{h['kind'].replace('_', ' ')}, "
              f"{Path(h['path']).name} {clock(h['start_s'])} to {clock(h['end_s'])}{', dropped' if h['state'] == 'dropped' else ''})\n     Why: {h['reason']}")
        for name, key in (("Tried", "tried"), ("Would rescue it", "rescue"), ("Second look", "look_note")):
            if h[key]:
                print(f"     {name}: {h[key]}")


def cmd_bring_back(a) -> None:
    with admin() as con:
        r = con.execute("select bring_back(%s, %s) r", [a.shelf, a.note]).fetchone()["r"]
    print(f"Card #{r['card']} is moving again at step {r['step'] if r['step'] != 2 else 3}")


def cmd_post_by(a) -> None:
    with admin() as con:
        con.execute("select set_post_by(%s, %s, %s)", [a.card, a.date, a.why])
    print(f"Card #{a.card} is posted by {a.date:%a %d %b}" if a.date else f"Card #{a.card} has no last day any more")


def cmd_retry_post(a) -> None:
    with admin() as con:
        failed = [r["platform"] for r in con.execute("select platform from posts where card_id = %s and state = 'failed' order by platform", [a.card]).fetchall()]
        if not failed:
            raise SystemExit(f"Card #{a.card} has no post that failed")
        con.execute("select retry_post(%s, %s)", [a.card, failed[0]])
    print(f"The Publisher looks in Metricool first, then sends card #{a.card} again to: {', '.join(failed)}")


def cmd_metricool(a) -> None:
    from cards.media import account
    try:
        if a.action == "connect":
            print("Metricool opens in your browser. Sign in there and allow it; this waits up to 5 minutes")
            account.connect()
        else:
            account.ready()
    except (ValueError, OSError) as e:
        raise SystemExit(str(e))
    print("Connected to Metricool")


def cmd_send(a) -> None:
    with admin() as con:
        con.execute("select send_approved(%s)", [a.card])
    print(f"The Publisher schedules card #{a.card} now, for the time you approved")


def cmd_produce(a) -> None:
    with admin() as con:
        con.execute("select produce(%s)", [a.source])
    print(f"Source {a.source} goes to the Producer")


def cmd_resume(a) -> None:
    with admin() as con:
        n = con.execute("select resume_now() n").fetchone()["n"]
    print("Trying again now" if n else "Nothing was paused")


def cmd_model(a) -> None:
    with admin() as con:
        if a.role:
            if not a.model:
                raise SystemExit("Name the model too")
            con.execute("select set_model(%s, %s, %s)", [a.role, a.model, a.provider])
        for r in con.execute("select name, current_model(name) model, current_provider(name) provider from roles where ai and not retired order by name"):
            print(f"{r['name']:<12} {r['model'] or 'no model chosen: it waits'}" + (f"  ({r['provider']})" if r["model"] else ""))


def cmd_footage(a) -> None:
    with admin() as con:
        for f in con.execute("""select f.*, s.path, (select count(distinct u.card_id) from uses u where u.footage_id = f.id) used from footage f
                                join sources s on s.id = f.source_id where %s::text is null or f.kind = %s order by f.kind, f.filmed_at desc nulls last""",
                             [a.kind, a.kind]):
            filmed = f"filmed {f['filmed_at'].astimezone():%b %-d}" if f["filmed_at"] else "no date"
            print(f"{f['id']:<4} {f['kind']:<9}{Path(f['path']).name:<22}{f['start_s']}-{f['end_s']} s  {f['view'] or ''} {f['label'][:60]}  {filmed}  used {f['used']}x")


def cmd_tag(a) -> None:
    views = pack.load()["kinds"][known_kind(a.kind)].get("views")
    if a.view and a.view not in (views or []):
        raise SystemExit(f"{a.kind} footage has " + (f"these views: {', '.join(views)}" if views else "no views"))
    with admin() as con:
        n = con.execute("select add_footage(%s, %s, %s::numeric, %s::numeric, %s, %s) n", [a.source, a.kind, a.start, a.end, a.label, a.view]).fetchone()["n"]
    print(f"Saved as footage {n}")


def cmd_filmed(a) -> None:
    """The admin's word for the day some footage was filmed. It is used on screen instead of the camera's own date."""
    with admin() as con:
        n = con.execute("select set_filmed(%s, %s) n", [a.footage, a.day]).fetchone()["n"]
    print(f"Footage {a.footage} was filmed on {a.day:%b} {a.day.day}, {a.day.year}" + (f", with {n - 1} more from the same video" if n > 1 else ""))


def cmd_label(a) -> None:
    """The admin's answer to a question about footage, or a better label."""
    with admin() as con:
        f = con.execute("select * from footage where id = %s", [a.footage]).fetchone()
        if not f:
            raise SystemExit(f"There is no footage {a.footage}")
        con.execute("select add_footage(%s, %s, %s, %s, %s, %s, null, %s)", [f["source_id"], f["kind"], f["start_s"], f["end_s"], a.label, f["view"],
                                                                         Jsonb({k: v for k, v in f["details"].items() if k != "question"})])
    print(f"Footage {a.footage}: {a.label}")


def cmd_measured(a) -> None:
    """Measurements on the day some footage was filmed, for all footage of that kind and day, as the pack's comparison names them."""
    wanted = {x["name"]: x for x in (pack.comparison() or {}).get("measurements", [])}
    if not wanted:
        raise SystemExit("The creator pack has no measurements")
    got = {}
    for item in a.values:
        name, _, value = item.partition("=")
        x = wanted.get(name)
        if not x or not value.strip():
            raise SystemExit(f"Give each as name=value, with a name among: {', '.join(wanted)}")
        if x.get("unit"):
            try:
                got[name] = float(value)
            except ValueError:
                raise SystemExit(f"{name} is a number in {x['unit']}") from None
            if not x.get("least", float("-inf")) <= got[name] <= x.get("most", float("inf")):
                raise SystemExit(f"{name} is between {x.get('least')} and {x.get('most')} {x['unit']}")
        else:
            got[name] = value.strip()
    with admin() as con:
        f = con.execute("select kind, coalesce(details ->> 'filmed_on', filmed_at::date::text) on_day from footage where id = %s", [a.footage]).fetchone()
        if not f or not f["on_day"]:
            raise SystemExit(f"There is no footage {a.footage} with a date")
        same = con.execute("""select * from footage where kind = %s and coalesce(details ->> 'filmed_on', filmed_at::date::text) = %s""",
                           [f["kind"], f["on_day"]]).fetchall()
        for x in same:
            con.execute("select add_footage(%s, %s, %s, %s, %s, %s, null, %s)", [x["source_id"], x["kind"], x["start_s"], x["end_s"], x["label"], x["view"],
                        Jsonb({**x["details"], **got})])
    said = [f"{k} {v:g} {wanted[k]['unit']}" if isinstance(v, float) else f"{k} {v}" for k, v in got.items()]
    print(f"{f['on_day']}: {', '.join(said)}, for footage {', '.join(str(x['id']) for x in same)}")


def known_kind(name: str) -> str:
    if name not in pack.load()["kinds"]:
        raise SystemExit(f"There is no footage kind {name}. The creator pack has: {', '.join(pack.load()['kinds'])}")
    return name


def cmd_lines(a) -> None:
    with admin() as con:
        for x in con.execute("""select l.*, s.path from lines l join sources s on s.id = l.source_id where l.search @@ websearch_to_tsquery('english', %s)
                                order by ts_rank(l.search, websearch_to_tsquery('english', %s)) desc limit 30""", [a.words, a.words]):
            print(f"source {x['source_id']} {clock(x['start_s'])}  {x['words']}")


USAGE_BY = {"day": "to_char(at, 'YYYY-MM-DD')", "role": "role", "card": "coalesce('card ' || card_id, 'source ' || source_id, '-')",
            "model": "coalesce(model_used, model_asked)"}


def cmd_usage(a) -> None:
    by = USAGE_BY[a.by]
    with admin() as con:
        rows = con.execute(f"""select {by} as what, count(*) as calls, sum(input_tokens + cache_read_tokens + cache_write_tokens) as tokens_in,
                                      sum(output_tokens) as tokens_out, round(sum(cost_usd), 2) as cost
                                 from inference where at > now() - make_interval(days => %s) group by 1 order by 1""", [a.days]).fetchall()
    print(f"{a.by:<16}{'calls':>7}{'tokens in':>14}{'tokens out':>12}{'cost $':>10}")
    for r in rows:
        print(f"{str(r['what']):<16}{r['calls']:>7}{r['tokens_in'] or 0:>14,}{r['tokens_out'] or 0:>12,}{r['cost'] or 0:>10}")
    print(f"{'all':<16}{sum(r['calls'] for r in rows):>7}{sum(r['tokens_in'] or 0 for r in rows):>14,}"
          f"{sum(r['tokens_out'] or 0 for r in rows):>12,}{sum(r['cost'] or 0 for r in rows):>10}")


def parse_brief(text: str) -> dict:
    out, key = {}, None
    for line in text.splitlines():
        m = re.match(r"\s*(goal|look for|avoid|tone|must[- ]have)\s*:(.*)", line, re.I)
        if m:
            key = BRIEF[m[1].lower()]
            if key in out:
                raise SystemExit(f'"{m[1]}" appears twice in the brief')
            out[key] = m[2].strip()
        elif key and line.strip():
            out[key] = (out[key] + "\n" + line.strip()).strip()
        elif line.strip():
            raise SystemExit(f'The brief must start with "Goal:". This line is before it: {line.strip()[:60]}')
    if not out.get("goal"):
        raise SystemExit('The brief needs a "Goal:"')
    return out


def cmd_brief(a) -> None:
    b = parse_brief(Path(a.file).read_text())
    for label, key in (("Goal", "goal"), ("Look for", "look_for"), ("Avoid", "avoid"), ("Tone", "tone"), ("Must-have", "must_have")):
        print(f"{label}: {b.get(key) or '(empty)'}")
    if not a.yes and input("\nSave this brief? It applies to new cards only. [y/N] ").strip().lower() != "y":
        raise SystemExit("Not saved")
    with admin() as con:
        n = con.execute("select save_brief(%(goal)s, %(look_for)s, %(avoid)s, %(tone)s, %(must_have)s) n",
                        {k: b.get(k, "") for k in ("goal", "look_for", "avoid", "tone", "must_have")}).fetchone()["n"]
    print(f"Saved as brief {n}")


def cmd_add(a) -> None:
    path = Path(a.file).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"No file at {path}")
    try:
        seconds = media.shape(path)["duration"]
    except ValueError as e:
        raise SystemExit(str(e)) from None
    with admin() as con:
        n = con.execute("select add_source(%s, %s, %s::numeric, null, %s, %s) n",
                        [str(path), media.sha256(path), seconds, a.kind, chores.filmed_at(path)]).fetchone()["n"]
    print(f"Received as source {n}: {path.name}, {clock(seconds)}")


# ---------------------------------------------------------------- agents

def agent(query: str, params: list) -> None:
    token = os.environ.get("CARDS_TOKEN")
    if not token:
        raise SystemExit("CARDS_TOKEN is not set. Agent commands need a run token")
    with server.connect("cards_agent") as con:
        print(json.dumps(con.execute(query, [token, *params]).fetchone()[0], indent=1, default=str))


def as_json(text: str) -> Jsonb:
    try:
        return Jsonb(json.loads(text))
    except ValueError:
        raise argparse.ArgumentTypeError("not valid JSON") from None


def cmd_job(a) -> None:
    agent("select my_job(%s)", [])


def cmd_pick(a) -> None:
    agent("select pick_moment(%s, %s, %s::numeric, %s::numeric, %s, %s, %s, %s, %s, %s)",
          [a.label, a.start, a.end, a.point, a.why, a.type, a.plan, a.time, a.replaces])


def cmd_shelve(a) -> None:
    agent("select shelve(%s, %s, %s)", [a.item, a.card])


def cmd_punch(a) -> None:
    agent("select punch(%s, %s, %s, %s, %s, %s, %s, %s)", [a.card, a.version, a.step, a.result, a.scope, a.proof, a.reason])


def cmd_ask(a) -> None:
    agent("select ask(%s, %s, %s, %s, %s::numeric)", [a.card, a.version, a.question, a.at])


def cmd_decide(a) -> None:
    agent("select producer_decide(%s, %s, %s, %s)", [a.card, a.choice, a.reason])


def cmd_done(a) -> None:
    agent("select producer_done(%s, %s)", [a.note])


# ---------------------------------------------------------------- upkeep

def cmd_setup(a) -> None:
    server.create()
    server.start()
    done = server.migrate()
    server.helpers()
    print(f"Database ready in {server.home()}. " + (f"Applied {', '.join(done)}" if done else "Nothing new to apply"))


def cmd_db(a) -> None:
    if a.action == "stop" and service.loaded():
        raise SystemExit("The listener would start it again. Run: cards listener stop")
    if a.action != "status":
        getattr(server, a.action)()
    print("Database running" if server.running() else "Database stopped")


def cmd_backup(a) -> None:
    print(f"Saved in {server.home() / 'backups'}: {backup.make()}")


def cmd_restore(a) -> None:
    counts = backup.restore(Path(a.folder).expanduser().resolve())
    print(f"Restored into {server.home()}: " + ", ".join(f"{n} {t}" for t, n in counts.items()) + ". Now run: cards setup")


def cmd_chore(a) -> None:
    raise SystemExit(chores.run(a.name))


def beat():
    """Seconds since the listener last reported, or None."""
    with admin() as con:
        row = con.execute("select extract(epoch from clock_timestamp() - beat_at) s from listener_status").fetchone()
    return row and float(row["s"])


def cmd_listener(a) -> None:
    if a.action == "log":
        path = server.home() / "logs/listener.log"
        if not path.exists():
            raise SystemExit("The listener has not written a log yet")
        os.execv("/usr/bin/tail", ["tail", "-n", "40", *(["-f"] if a.follow else []), str(path)])
    if a.action != "status":
        if a.action == "start":
            launcher.load()  # refuse a broken agents.json now, not in the background
        getattr(service, a.action)()
    print("Listener running" if service.loaded() else "Listener stopped")


def cmd_telegram(a) -> None:
    from cards.interfaces import telegram
    from cards.media import share
    if a.action == "setup":
        import getpass
        share.folder()                                          # refuse now if the profile has no folder for clips
        token = getpass.getpass("Bot token from @BotFather (it is not shown): ").strip()
        if not token:
            raise SystemExit("No token given; nothing was changed")
        try:
            name, code = telegram.setup(token)
        except telegram.Refused as e:
            raise SystemExit(f"Telegram did not accept the token: {e}")
        print(f"Saved. Open @{name} in Telegram and send it this message:\n\n  /start {code}\n\n"
              "That account is then the only one it obeys. Start the bot with: cards telegram start")
        return
    if a.action == "send":
        if a.card is None:
            raise SystemExit("Which card? cards telegram send 9")
        with admin() as con:
            con.execute("select telegram_send(%s)", [a.card])
        print(f"Card #{a.card} goes out with the next message the bot sends" + ("" if service.loaded("telegram") else
              ". The bot is stopped: cards telegram start"))
        return
    if a.action in ("review", "ask"):
        if a.card is None or a.action == "ask" and not a.words:
            raise SystemExit("Which one? cards telegram review <video>, or cards telegram ask <shelf> \"question\"")
        with admin() as con:
            con.execute("select telegram_send_review(%s)" if a.action == "review" else "select telegram_ask(%s, %s)",
                        [a.card, *([a.words] if a.action == "ask" else [])])
        print("It goes out with the next message the bot sends")
        return
    if a.action == "log":
        path = server.home() / "logs/telegram.log"
        if not path.exists():
            raise SystemExit("The bot has not written a log yet")
        os.execv("/usr/bin/tail", ["tail", "-n", "40", *(["-f"] if a.follow else []), str(path)])
    if a.action == "start" and not server.passwords().get("telegram_token"):
        raise SystemExit("Telegram is not set up yet. Run: cards telegram setup")
    if a.action != "status":
        getattr(service, a.action)("telegram")
    with admin() as con:
        o = con.execute("select claimed_at from telegram_owner").fetchone()
        waiting = con.execute("select count(*) n from messages where sent_at is null and answered_at is null and failures < 3").fetchone()["n"]
    print(("Bot running" if service.loaded("telegram") else "Bot stopped") + (f", connected since {when(o['claimed_at'])}" if o else
          ", not connected to an account yet") + (f", {waiting} message(s) waiting to be sent" if waiting else ""))


def checks():
    """(name, True | False | None for not built or set up yet, detail)"""
    up = server.running()
    yield "Database", up, "PostgreSQL 18, private socket only" if up else "Stopped. Run: cards db start"
    if up:
        left = server.pending()
        yield "Migrations", not left, "up to date" if not left else f"Not applied: {', '.join(left)}. Run: cards setup"
        with admin() as con:
            s = con.execute("select * from settings").fetchone()
            jobs = con.execute("select * from chores order by name").fetchall() if not left else []
        yield "Posting", True, f"POSTING_ENABLED={str(s['posting_enabled']).lower()}, AUTO_APPROVE={str(s['auto_approve']).lower()}"
        for r in jobs:
            yield f"Job: {r['name']}", not r["failures"], (f"last done {when(r['ok_at'])}" if r["ok_at"] else "never finished") + (
                f"; failed {r['failures']} times since: {r['error']}" if r["failures"] else f"; {r['note']}" if r["note"] else "")
        age = beat() if not left else None
        on = service.loaded()
        good = on and age is not None and age < 90
        yield "Listener", good, (f"heard from {age:.0f} s ago; roles on: {', '.join(launcher.switches(launcher.load()['roles'])) or 'none'}" if good
                                 else "running, but not reporting. Run: cards listener log" if on else "Stopped. Run: cards listener start")
        if not left:
            with admin() as con:
                o = con.execute("select 1 from telegram_owner").fetchone()
                failed = con.execute("select count(*) n from messages where sent_at is null and answered_at is null and failures >= 3").fetchone()["n"]
            bot = service.loaded("telegram")
            yield "Telegram", (bot and not failed) if o else None, (
                ("waiting for /start <code> in Telegram" if bot else "waiting for /start <code>, but the bot is stopped. Run: cards telegram start")
                if not o and server.passwords().get("telegram_claim") else
                "not set up. Run: cards telegram setup" if not o else "Stopped. Run: cards telegram start" if not bot
                else f"{failed} message(s) could not be sent. Run: cards telegram log" if failed else "running and connected")
    mode = (server.home() / "secrets.json").stat().st_mode & 0o777 if (server.home() / "secrets.json").exists() else None
    yield "Secrets", mode == 0o600, "owner-only" if mode == 0o600 else "secrets.json is missing or readable by others"
    free = shutil.disk_usage(Path.home()).free / 1e9
    yield "Disk", free >= MIN_FREE_GB, f"{free:.0f} GB free; rendering needs {MIN_FREE_GB}"
    lock = STUDIO / "workspace/.render.lock"
    yield "Render lock", True, "a render is running, here or in another copy; a new one waits its turn" if lock.exists() else "free"
    render = ROOT / "render/node_modules/@remotion/compositor-darwin-x64/ffmpeg"
    yield "Renderer", render.exists(), "installed" if render.exists() else "render/node_modules is missing. See docs/content-agents.md"
    try:
        yield "ffmpeg", True, media.tool()
    except ValueError as e:
        yield "ffmpeg", False, str(e)
    player = (server.home() / "bin/play").exists()
    yield "Mac player", True, "built" if player else "not built: ffmpeg's own check is enough. On a Mac, cards setup builds it"
    node = Path.home() / f".nvm/versions/node/v{NODE}/bin/node"
    got = subprocess.run([node, "--version"], capture_output=True, text=True).stdout.strip() if node.exists() else ""
    yield "Node", got == f"v{NODE}", got or f"v{NODE} is not installed"
    try:
        off = json.loads((Path.home() / ".claude/settings.json").read_text()).get("env", {}).get("DISABLE_AUTOUPDATER") == "1"
    except (OSError, ValueError):
        off = False
    yield "Claude updates", off, "automatic updates are off" if off else 'DISABLE_AUTOUPDATER is not "1" in ~/.claude/settings.json'
    yield "Producer", None, "not built yet (step 5)"
    yield "Publisher", None, "dry runs while posting is off, else schedules in Metricool (ADR-0018, ADR-0020)"
    login = server.home() / "metricool.json"
    yield "Metricool", login.exists() or None, "signed in; cards metricool status asks it" if login.exists() else "not signed in. Run: cards metricool connect"
    try:
        yield "Post times", bool(slots.load()) or None, ", ".join(slots.load().get("times", [])) or "no posting.json, so approving asks for a time"
    except (ValueError, TypeError) as e:
        yield "Post times", False, str(e)


def cmd_doctor(a) -> None:
    bad = 0
    for name, ok, detail in checks():
        bad += ok is False
        print(f"{'--' if ok is None else 'ok' if ok else 'NO':<4}{name:<16}{detail}")
    sys.exit(1 if bad else 0)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="cards", description="The punch card. The admin's commands first, then the agents'.")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def add(name, fn, about, card=False, version=False):
        s = sub.add_parser(name, help=about, description=about)
        s.set_defaults(fn=fn)
        if card:
            s.add_argument("card", type=lambda t: int(t.lstrip("#")))
        if version:
            s.add_argument("--version", type=int, help="refuse unless this is the current version")
        return s

    add("status", cmd_status, "Every card and what it is waiting for")
    add("show", cmd_show, "One card, its copy and its history", card=True)
    add("legend", cmd_legend, "The seven steps")
    s = add("brief", cmd_brief, "Save a brief from a text file (Goal, Look for, Avoid, Tone, Must-have)")
    s.add_argument("file")
    s.add_argument("--yes", action="store_true", help="save without asking")
    s = add("add", cmd_add, "Receive a video")
    s.add_argument("file")
    s.add_argument("--kind", choices=["live", "talking_head", "voiceover", "broll"], default="live")
    s = add("approve", cmd_approve, "Approve a ready clip", card=True, version=True)
    s.add_argument("--time", type=a_time, help='post time, like "2026-12-26 19:00" (default: the proposed time)')
    s.add_argument("--platform", action="append", choices=list(profile.PLATFORMS), help="default: every platform with copy")
    add("hold", cmd_hold, "Keep a ready clip waiting", card=True, version=True).add_argument("reason", nargs="?")
    add("drop", cmd_drop, "Close a card", card=True, version=True).add_argument("reason")
    add("undo", cmd_undo, "Undo an approval, hold or drop", card=True).add_argument("reason", nargs="?")
    s = add("redo", cmd_redo, "Send a ready clip back", card=True, version=True)
    s.add_argument("reason")
    s.add_argument("--scope", choices=["edit", "copy"], default="edit")
    add("resolve", cmd_resolve, "Answer a question or unstick a card", card=True).add_argument("note")
    add("rule", cmd_rule, "Tell the Strategist something that holds for every clip").add_argument("words")
    add("proposals", cmd_proposals, "The Strategist's skill changes and where each one is")
    s = add("proposal", cmd_proposal, "Show one skill change, or answer it")
    s.add_argument("proposal", type=lambda t: int(t.lstrip("#")))
    s.add_argument("answer", nargs="?", choices=["yes", "no", "rollback"])
    s.add_argument("words", nargs="?", help="why, for the Strategist")
    add("retry", cmd_retry, "Give a source back to the Producer after it failed twice").add_argument("source", type=int)
    add("shelf", cmd_shelf, "What was set aside, and why").add_argument("--dropped", action="store_true", help="also what did not fit the direction")
    s = add("bring-back", cmd_bring_back, "Take something off the shelf and make it")
    s.add_argument("shelf", type=int)
    s.add_argument("note")
    s = add("post-by", cmd_post_by, "Say until when a clip makes sense. Without a date: always", card=True)
    s.add_argument("date", type=date.fromisoformat, nargs="?", help="like 2027-01-03")
    s.add_argument("why", nargs="?")
    add("send", cmd_send, "Schedule a clip that was approved while posting was off", card=True)
    s = add("retry-post", cmd_retry_post, "Send a clip's failed platforms again, after checking nothing is there", card=True)
    s.add_argument("platform", choices=list(profile.PLATFORMS))
    add("produce", cmd_produce, "Give a video from the library to the Producer").add_argument("source", type=int)
    add("resume", cmd_resume, "Try again now, after a pause")
    s = add("model", cmd_model, "Which model each role uses, or change one")
    s.add_argument("role", nargs="?")
    s.add_argument("model", nargs="?")
    s.add_argument("--provider", default="claude_code", help="what runs the model (default claude_code)")
    add("footage", cmd_footage, "The footage library").add_argument("kind", nargs="?")
    s = add("tag", cmd_tag, "Add a stretch of a video to the footage library")
    s.add_argument("source", type=int)
    s.add_argument("kind")
    s.add_argument("start")
    s.add_argument("end")
    s.add_argument("label")
    s.add_argument("--view", help="one of the kind's views in the creator pack")
    s = add("filmed", cmd_filmed, "Say on which day some footage was filmed, if the camera didn't")
    s.add_argument("footage", type=int)
    s.add_argument("day", type=date.fromisoformat, help="like 2026-12-06")
    s = add("label", cmd_label, "Say what some footage shows, or answer the question about it")
    s.add_argument("footage", type=int)
    s.add_argument("label")
    s = add("measured", cmd_measured, "Save measurements on the day some footage was filmed, for a comparison")
    s.add_argument("footage", type=int)
    s.add_argument("values", nargs="+", help="name=value for each, as the creator pack names them")
    add("lines", cmd_lines, "Search everything that was said").add_argument("words")
    s = add("usage", cmd_usage, "Model calls, tokens and cost, by day, role, card or model")
    s.add_argument("--by", choices=list(USAGE_BY), default="day")
    s.add_argument("--days", type=int, default=7, help="how far back (default 7)")
    s = add("listener", cmd_listener, "Start, stop or check the listener, or read its log")
    s.add_argument("action", choices=["start", "stop", "status", "log"])
    s.add_argument("-f", "--follow", action="store_true", help="keep showing new log lines")
    s = add("telegram", cmd_telegram, "Set up, start, stop or check the Telegram bot, read its log, or send it a clip")
    s.add_argument("action", choices=["setup", "start", "stop", "status", "log", "send", "review", "ask"])
    s.add_argument("card", type=int, nargs="?", help="for send: a card waiting for your decision; for review: a video; for ask: something on the shelf")
    s.add_argument("words", nargs="?", help="for ask: the question")
    s.add_argument("-f", "--follow", action="store_true", help="keep showing new log lines")
    add("doctor", cmd_doctor, "Check that everything is in order")
    add("setup", cmd_setup, "Create the database or bring it up to date")
    add("metricool", cmd_metricool, "Sign in to Metricool, or check that it works").add_argument("action", choices=["connect", "status"])
    add("db", cmd_db, "Start, stop or check the database").add_argument("action", choices=["start", "stop", "status"])

    add("backup", cmd_backup, "Back up the database and the private files now")
    add("restore", cmd_restore, "Restore a backup into an empty CARDS_HOME").add_argument("folder")
    add("chore", cmd_chore, "Run one of the listener's jobs now").add_argument("name", choices=[*chores.NAMES, "tidy"])

    add("job", cmd_job, "Agent: what this run is for")
    s = add("pick", cmd_pick, "Producer: create a card from a moment")
    for f in ("label", "start", "end", "point", "why"):
        s.add_argument(f"--{f}", required=True)
    s.add_argument("--type", required=True, help="a video type, see: cards job")
    s.add_argument("--plan", type=as_json, required=True, help="JSON: hook, stay, stretches, opener, opener_why, question (what a viewer asked, only if they answer one), notes")
    s.add_argument("--time", type=a_time)
    s.add_argument("--replaces", type=int, help="the card this one takes over from")
    s = add("shelve", cmd_shelve, "Producer: set a moment, or a card waiting for it, aside")
    s.add_argument("--item", type=as_json, required=True, help="JSON: label, start_s, end_s, point, type, reason, tried, rescue; off_direction for a drop")
    s.add_argument("--card", type=int)
    add("done", cmd_done, "Producer: finished with this source, also when nothing is worth posting").add_argument("note")
    s = add("punch", cmd_punch, "Agent: punch a step", card=True)
    s.add_argument("version", type=int)
    s.add_argument("step", type=int)
    s.add_argument("result", choices=["pass", "redo", "stuck", "would_send_back"])
    s.add_argument("--scope", choices=["edit", "copy", "both"])
    s.add_argument("--proof", type=as_json, default=Jsonb({}), help="JSON")
    s.add_argument("--reason")
    s = add("ask", cmd_ask, "Agent: ask the admin a question", card=True)
    s.add_argument("version", type=int)
    s.add_argument("question")
    s.add_argument("--at", help="seconds into the source")
    s = add("decide", cmd_decide, "Producer: drop, send or resolve a card waiting for it", card=True)
    s.add_argument("choice", choices=["drop", "send", "resolve"])
    s.add_argument("reason")
    return p


def main(argv=None) -> None:
    a = parser().parse_args(argv)
    try:
        a.fn(a)
    except psycopg.errors.RaiseException as e:
        sys.exit(f"Refused ({e.diag.message_detail}): {e.diag.message_primary}")
    except psycopg.DataError as e:
        sys.exit(f"Refused (bad_value): {e.diag.message_primary}")
    except (psycopg.OperationalError, FileNotFoundError) as e:
        if a.cmd != "setup" and not server.running():
            sys.exit("The database is not running. Run: cards db start  (first time: cards setup)")
        raise e


if __name__ == "__main__":
    main()
