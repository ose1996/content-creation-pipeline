# Learning metrics

Local measurement of model attempts and verified jobs. Recording and reporting call no model or service, allocate no
comparison and change no model.

## What is recorded

`common.claude_cli` appends one row per launch to `workspace/claude-usage.jsonl`, including launches that time out,
can't start, exit nonzero or reply with something that isn't JSON. A metering failure is ignored: the call's result or
exception is unchanged, and that attempt is then missing from the log.

The strict planner read in `engine/supervised.py` (stream-json) records one row per launch too, from the final result
event only; a launch with no result event has unknown usage and model. The automatic release's create call in
`engine/metricool_auto.py` is not in this log.

A row holds numbers, fixed categories and short identifiers only: no prompt, command, reply, error text or path.

| Field | Meaning |
| --- | --- |
| `attempt_id` | new for every launch; a retry is another attempt |
| `step`, `purpose`, `task` | the script, `common.purpose()`, and the caller's task if it named one |
| `job_id`, `skill_version`, `effort`, `cohort`, `assignment` | only what the caller passed to `common.attempt_context()`; otherwise null |
| `requested_model`, `actual_models`, `models`, `model_status` | `--model` if given; what the reply's `modelUsage` reported (`unknown`, `single`, `multiple`) |
| `seconds`, `outcome`, `error` | elapsed time (a lower bound for `timeout`) and a fixed outcome category |
| `input`, `cache_write`, `cache_read`, `output` | reported tokens, else null |
| `cost_usd`, `cost_basis` | Claude Code's **estimate** (`cli_estimate`) or `unknown`; never a charge |
| `billing` | guessed from the environment, as before; the report treats it as unverified |

```python
with common.attempt_context(job_id="job-1", task="captions", skill_version="v2"):
    common.claude_cli(cmd, prompt, 600)
```

`engine/sync.py` names four tasks, each with a job ID that is a hash of the pipeline and the operation:

| Task | Call | Job ID from |
| --- | --- | --- |
| `planner-read` | the periodic planner read (not the reads a release makes) | the due run |
| `notion-read-fallback` | the views read through Claude when the API can't | the due run |
| `log-answer` | answering a Production log row | the row |
| `log-write-fallback` | queued rows written through Claude | the operation markers, only when **every** item in the batch has one |

A pipeline with no name, or an operation with part of its identity missing, gets no job ID. A job ID says which operation a call was for. It is not proof that the operation succeeded, and two attempts that share
one are not necessarily retries. Every other call has no task or job ID; skill versions, effort and cohorts stay
**unknown**, and with no receipts cost per verified job is unavailable.

The status page shows, besides its totals, attempts by task and actual model for today and the last 7 days, with
reported tokens, Claude Code's estimate and the median time. A row counts only with a real date no later than today (the
last 7 days start six days ago), and a count or cost that isn't a finite number from 0 to 1e15 is unknown. It reads only this Mac's log, which every pipeline shares.
Failed launches are counted as calls with unknown cost and tokens.

## Not recorded

This is not full runtime instrumentation. The log has none of the following, and the report does not work them out:

- tool names, call counts, units or tool costs;
- the rate source, version or date behind Claude Code's estimate;
- retries: each launch is its own attempt, with nothing marking it as a retry of another (attempts that share a
  `job_id` are not necessarily retries);
- human corrections, unless someone writes an `intervention` event;
- reasoning tokens, cache write retention, and a separate start time (`at` is when the row was written, in local time
  with its offset).

## The report

```sh
python3 engine/learning_metrics.py FILE [FILE ...] [--job ID] [--task T] [--purpose P] [--cohort C] [--step S]
                                   [--model M] [--since YYYY-MM-DD] [--until YYYY-MM-DD]
```

It reads only the files named, has no default path and prints JSON to stdout. Naming one file twice is an error.

### Rows you add by hand

Put these in your own JSONL file and pass it with the usage log. They are attestations by whoever writes the file: the
report checks their shape, not that they are true.

```json
{"row": "job_receipt", "schema": 1, "job_id": "job-1", "effect_id": "post-1", "revision": 1, "evidence_type": "destination_readback", "evidence_ref": "check-1"}
{"row": "billing", "schema": 1, "attempt_id": "<id>", "basis": "actual", "actual_usd": 0.12, "evidence": "invoice"}
{"row": "billing", "schema": 1, "attempt_id": "<id>", "basis": "subscription", "evidence": "subscription_record"}
{"row": "event", "schema": 1, "event_id": "event-1", "event": "intervention", "category": "wrong-cut", "source": "manual", "job_id": "job-1"}
```

- `evidence_type`: `destination_readback`, `operator_confirmation` or `artifact_check`. A model's claim or an exit
  status is not accepted.
- `evidence` for `actual`: `invoice` or `provider_console`.
- `event`: `intervention` or `triage`; `source`: `manual` or `synthetic`. Human corrections are not detected
  automatically: only events written this way are counted.
- A synthetic or manual attempt row is `{"row": "attempt", "schema": 2, "attempt_id": …}` with the fields above. Its
  cost and basis must agree: a number with `"cost_basis": "cli_estimate"`, or a null or absent `cost_usd` with
  `"unknown"` or no basis. Anything else, `actual` and `subscription` included, is rejected: a charge or subscription
  use goes in a `billing` row.

### Groups

`by_step`, `by_task`, `by_purpose`, `by_job_id`, `by_skill_version`, `by_cohort`, `by_assignment`,
`by_requested_model`, `by_actual_model` and `by_task_model_skill` (task, actual model and skill version together) each
put every attempt the filters kept in exactly one group, with `unknown` for a missing value. Do not add one grouping to
another. A group gives the estimate (`cost_usd_estimate`) and attested `billing` separately. Groups give no cost per
verified job: a group can hold only some of a job's attempts.

### Rules

- An exact repeat of an ID counts once. The same attempt, receipt (job, effect, revision), billing or event ID with
  different content is a conflict: every copy is left out and the report is incomplete.
- Rows from before attempt IDs (legacy) are never merged by content. They group by step and model, and have no job.
- Malformed, rejected and conflicting lines are listed by file name and line number. An unfinished last line is listed
  separately; it also marks the report incomplete.
- A total is null unless every attempt has the value; `known_total` and `unknown` show what is there.
- Median and p95 are nearest-rank, with `n`. Timeouts are reported apart, as lower bounds.
- A multi-model attempt counts once, in the `multiple` group. `per_model_usage` is a breakdown of the same usage, not
  an addition to it.
- Cost per verified job divides the cost of **all** attempts, failed and never-verified jobs included, by the distinct
  verified jobs. Estimate and actual are separate, and subscription use has no dollar figure. It is unavailable, with
  the reasons, when nothing is verified, input is incomplete, a filter is set, an attempt has no job, a verified job has
  no attempt, or that basis is missing or mixed for any attempt. The report can't tell whether a job's earlier
  attempts are in a file you didn't name.
