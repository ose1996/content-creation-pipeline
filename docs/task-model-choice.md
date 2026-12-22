# Task model choice (offline component)

`engine/task_model_choice.py` alternates two configured arms across tasks that were going to run anyway, so their
results can be compared without extra work. It calls no model or service itself and schedules nothing. **Nothing at
runtime uses it**: it is an offline component, and any use needs a later scoped review. The periodic planner read runs
the one model set by hand (below). There is no Codex adapter.

A decision is never permission to act. The caller's existing authorization, budget and retry rules apply unchanged.
The component reserves no quota and adds no authorization step: it compares the facts it is given.

## Use

```python
selector = Selector("/explicit/absolute/choice.sqlite3", enabled=True)  # disabled unless enabled=True
decision = selector.decide(action_id, policy, facts, already_attempted=False)
start = selector.mark_started(action_id)        # before launching
selector.record_outcome(action_id, verified="passed", actual_model="...", actual_skill="...",
                        actual_check="...", cost=3, latency_ms=900)
selector.record(action_id)                      # stored record and comparison result
selector.stop()                                 # later: selector.release()
```

- `Policy`: task type, policy version, a `default` and an `alternate` `Arm` (pinned model and skill, both required),
  and the pinned objective check. The two arms must differ.
- `Facts`: the check actually available, the `max_cost` and `max_quota` for this task, and per arm the model and skill
  seen, `entitled`, `skill_allowed`, `worst_cost` and `worst_quota`. Numbers are non-negative integers.
- Action ids, task types, versions, models, skills and checks are opaque ids: 1 to 128 of `A-Za-z0-9._:-`.
  Never put prompts, names or other raw data in them.
- `cost`, `worst_cost` and `max_cost` are bare integers. The caller must use one fixed unit and basis for all three,
  and likewise one quota unit for `worst_quota` and `max_quota`, unchanged for the life of a database. Neither is
  stored or checked here, so a stored `cost` must not be presented as an actual charge or an estimate unless the
  caller's own cost basis says which. Richer cost reporting belongs to OF-026, joined by action id.
- `arm` is a role, `default` or `alternate`. `default` means the caller does what it ordinarily does.

## Assignment

- Both arms must be admitted: matching identity and skill, entitled, skill allowed, the same known check, and worst
  cases within both maxima. Admitted actions alternate default, alternate, per task type and policy version.
- Otherwise the action gets the default, is not compared, and the sequence does not advance. This is remembered:
  a replay with better facts stays default.
- The first decision with valid pins freezes them for that task type and version. Different pins under the same
  version get `pins_changed`. Change the version to change pins.
- The same action id returns its stored assignment across retries and restarts. If its task type, version, arm pins
  or check differ, the result is `conflict` with no arm: the first launch may still be in flight. Budget, quota,
  entitlement and stop state are not part of that comparison.
- `assigned` never changes. `effective` falls back to default, and the action leaves the comparison, when an
  **unstarted** assignment loses eligibility or is stopped. Started actions are left alone.
- `already_attempted=True` means the caller knows the action already ran: it is never newly compared.

## Starting, retries and stop

`mark_started` returns `first=True` to one caller only. Later calls return `already_started`. If the process dies after
the marker, the outcome stays `unknown`: do not rerun because of this component. Only the caller's existing retry and
reconciliation rules apply, and they make no new paid retry or second (shadow) call for comparison.

`stop()`, with the selector still enabled, is the drain and reconciliation path: it prevents new comparisons and
withdraws every unstarted one, while started actions can still report outcomes. Disabling is not a drain: a disabled
selector reads and writes nothing, so in-flight outcomes cannot be recorded until it is enabled again.

`release()` is an ordinary resume, for example after a configuration change. It restores nothing withdrawn and is not a
reauthorization.

## Outcomes

Each record keeps the check pin (`check_pin`), the originally assigned model and skill (`assigned_*`) and the
effective ones (`requested_*`). Withdrawal changes only the effective pins. `record_outcome` keeps the actual model,
skill and check, and any fallback model, separate from the verified result. Pass only facts the caller already has:
a missing one stays unknown, and no extra call or grading is needed.
It can be called again to turn unknown values into known ones. A different value for a known field is `conflict` and writes
nothing, so report `cost` and `latency_ms` once, as totals of the ordinary attempts, when they are final.

`record()["result"]` for a compared action:

| Result | When |
| --- | --- |
| `non_success` | a fallback ran, another model or skill ran, or the pinned check failed |
| `success` | the pinned check passed, and the actual model and skill are both the requested ones |
| `unknown` | anything else, including a verdict from a missing or different check |

It is `None` for actions outside the comparison. A fallback stays in its original arm's group, with the attempts' cost
and latency.

## Disabled and store failures

While disabled, nothing is read or written; every decision is default and not compared, and `started` repeats the
caller's `already_attempted`.

If the database is locked (after 0.5 s), corrupt or unwritable, `decide` returns default with `store_unavailable` and
`started=None`: whether the action already started is unknown, which is not permission to retry. `mark_started`
returns `first=False`, `stop` and `release` return `False`, and `record` returns `None`. Check `stop`'s return value.
The database path must be on a local disk, in an existing folder.

## The periodic planner read

`engine/routine_planner.py`, set by `routine_planner` in the pipeline's `pipeline.json`. Only the read `engine/sync.py`
makes on its timer comes through it. A release's reads, every planner write and every creative task don't use these
settings. Comparing models is done by hand: set `model`, look at the results, set another. Nothing alternates, compares
or schedules a second call. An old `model_choice` section is ignored, and an old `model-choice.sqlite3` is left as it is.

| Setting | Effect |
| --- | --- |
| section or `verified_read` absent or `false` | the read is made as before |
| `verified_read` not `true` or `false` | as before, and the reason is printed |
| `verified_read: true` | the pinned, strictly verified call of `engine/supervised.py` with `--model`; the server's own answer is checked as a whole |
| and `model`, `max_cost` or `max_quota` missing or invalid | no call of either kind: the reason is printed and the snapshot is kept |

**Model.** `model` is exactly one of `claude-sonnet-5-6`, `claude-opus-5-6` or `claude-haiku-4-5-20251001`. Aliases,
other dates and suffixed forms are refused. That an ID is listed doesn't show the account may use it: Haiku's access
hasn't been tried. There is no fallback model. The read is used only when every assistant message and the result's
`modelUsage` name exactly this model, so a reply that also reports a helper model is unreadable. A change applies from
the next due run.

**Limits.** A verified read needs both, in `routine_planner` itself:

- `max_cost`: a whole number of US cents from 1 to 1000, passed to this read's CLI call as `--max-budget-usd` (`100` is
  `1.00`). Claude Code 2.1.353's `--help` describes the flag as the maximum dollar amount to spend on API calls, with
  `--print` only. Treat it as a stop threshold on the CLI's own cost estimate, not a hard limit on a bill. How it behaves
  on a Max or Pro sign-in, where use counts against the plan's limits, hasn't been tried. A read whose reported estimate
  is above `max_cost` is unreadable too.
- `max_quota`: exactly `1`, one launch per due run.

A read stopped at its budget is unreadable even if its answer had already arrived. Like a timeout, a refused model or any
other failure, it uses up its due run: nothing is retried before the next one. The next due run does launch again, so
turning `verified_read` off after a failure is a manual step. No other model call gets the flag.

**The check.** The CLI's events show a session offering only the planner read, and exactly one call with exactly the
brand, timezone and dates; the result is one complete JSON page; every entry has a unique uuid, a publication time with
no offset, `draft`, `text` and at least one provider with a network and a status that is `PENDING`, `PUBLISHED` or
`AWAITING_CONFIRMATION`; no field sync reads has the wrong type; no key or uuid is repeated. Other fields are ignored.
The CLI's stream must end in its one result event, a successful one, and the one tool result must be text only. Anything
else is unreadable: sync keeps its snapshot, reports the trouble as before and makes **no fallback call**. These stream,
model and status rules are this periodic read's alone.

A session offered anything more than the planner read is `not_scoped`, here and in a release's reads. The log then says
the permission mode, which known tool names were offered, how many unknown ones, and how often the read was called.

Only those three statuses are known to the engine and its fixtures. A live planner holding any other state (a failed or
publishing entry, say) is held until that state is reviewed and added.

**Before turning `verified_read` on.** No read through this path has succeeded against the live service. The read covers
30 days back to 60 ahead: if the CLI truncates that answer or saves it to a file, or the live entries differ from the
shape above, every read is held and the snapshot goes stale. The pinned Metricool server must be configured on the Mac.

**Receipts.** The action ID is a hash of the pipeline and the due run's stamp. Before the launch it is stored as
`started` in `workspace/<name>/planner-read-receipts.sqlite3`; an action that already has a receipt is not read again
(`--force` counts as a new one). With no ID, or a store that can't be read or written, no call is made. The receipt then
becomes `verified` or `unknown` and keeps the requested model, the actual one when the reply names exactly one, a fixed
reason name, the elapsed time and Claude Code's cost estimate (not a charge). No content is stored. A receipt that stays
`started` means what happened isn't known. If the result can't be saved, the read isn't used.
