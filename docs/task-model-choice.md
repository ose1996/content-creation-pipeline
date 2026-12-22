# Task model choice (offline component)

`engine/task_model_choice.py` alternates two configured arms across tasks that were going to run anyway, so their
results can be compared without extra work. **It is not active.** Nothing imports it, it calls no model or service,
and it schedules nothing. Wiring it into a runtime call, a Codex tool adapter and supported model access each need a
later scoped review.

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
