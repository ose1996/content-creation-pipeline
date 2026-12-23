# Content studio

Record a video on your phone → get back a finished, captioned short-form draft. Runs on your own Mac;
nothing runs on GitHub. One shared engine, any number of **pipelines** (one per channel/brand).

## What you do

1. Film yourself talking.
2. Upload it to your pipeline's Google Drive inbox folder (e.g. `My Drive/My Channel Inbox`).
3. ~10 min later you get a notification; the draft and a "check before posting" note are in the ready folder
   (e.g. `My Drive/My Channel Ready`). Post it or skip it.

## What the Mac does (every minute, in the background)

`engine/watch.sh <pipeline>` copies new videos from the Drive inbox (originals move to `Processed/`),
optionally pulls an iCloud Photos album, then:

| Step | Script |
|---|---|
| Transcribe (Whisper, local), contact sheet, metadata | `engine/ingest.py` |
| Find the planner's brief for this video in the Notion content calendar (on-screen title, edit notes, approved copy) | `engine/brief.py` |
| Plan the edit (scenes from the take with source timestamps, title (the brief's wins), subtitle, data card, caption fixes, flags) + post copy, and post it as a versioned **pre-edit script** on the Notion card, review Pending | `engine/script.py new` (planning in `engine/autoedit.py`) |
| Every 10 min: read waiting cards. **Approved** (this exact version) → apply the reviewer's corrections → cut dead air, render exactly that, deliver. **Changes requested** → next script version | `engine/script.py check` |
| Template (word-by-word captions, title, data card, fades), themed per pipeline | `render/src/Short.tsx` |

Then `engine/publish.py` puts each draft into **Metricool as an unpublished draft** with proposed captions
(TikTok title/text, YouTube Shorts title/description/tags) for the pipeline's reviewer to edit, approve and schedule.
Nothing is published automatically. Needs `metricool.brand_id` in `pipeline.json`, the Metricool connector
authenticated in Claude Code (`claude mcp add --transport http --scope user metricool https://ai.metricool.com/mcp`,
then `/mcp` → Authenticate), and rclone connected to the same Google account (`RCLONE_REMOTE` in the
pipeline's `local.env`): Metricool only fetches Drive videos shared as "anyone with the link", so the pipeline
turns that on (view only) for each draft video it sends.

**Nothing is scheduled without the creator's sign-off on the exact render** (`"approval": {"render_signoff": true}`
in `pipeline.json`, and `NOTION_TOKEN` in `local.env`: a read-only Notion integration connected to the content
calendar). When the reviewer sets a card's Publish decision to Schedule, `engine/release.py` reads the card directly
from Notion's API, not through a language model: its Script version and Pre-edit review (Approved, no newer
version), and the line under the card's **Founder sign-off** heading,
`<creator> approved render v<N> · <file name> · Drive file ID <id>`. It then checks that Drive's copy has the
render's bytes, and that every platform's Metricool entry is an unpublished draft with byte-identical media and the
approved copy. Only then does it schedule each entry at the card's Publish time, read it back, and report per
platform. Any failed check leaves everything unpublished and is reported in the Production log.
Last, editorial spacing: on each platform, the scheduled or published post just before and just after the slot is
compared by topic (same viewer question and payoff = similar). A similar or unclear neighbour under 48 hours away,
with no other post between them, isn't scheduled: the reviewer gets a "Check spacing" row and either replies
"Spacing OK" (for exactly that time and those neighbours) or picks another time. Distinct topics never ask. Drafts carry a
placeholder date 30 days out (never a chosen time). Tests with fixture data: `python3 -m unittest discover tests`.

**Nothing renders without an approved script.** The reviewer (e.g. the Dot agent) reads the pre-edit script on
the content-calendar card (overview, every scene with output and source timestamps and the exact spoken words,
on-screen text, post copy per network), may correct it in place, then sets the card's **Pre-edit review** to
Approved or Changes requested (reason under "Dot's notes"). **Script version** names the version under review;
approval of an older version doesn't count. A revision can drop or restore whole scenes, remove exact words inside a
scene (cut on the word timings; no padding ever reaches into a left-out word, so nothing stray is heard at a join),
fix caption spelling and change on-screen text and copy. Corrections production can't make from the take
(reordering, new footage) hold the draft and post a Held row instead of guessing or posting a version that ignores
them. Changes requested banks a cut only when a strict read of the notes finds an explicit current instruction to bank
or drop it; Bank as a release hold, history or unclear notes get a new version. Approving the edit is not approval to publish. Needs the
calendar to have a "Pre-edit review" select (Pending / Approved / Changes requested) and a "Script version" text
property. Videos with no matching card get a new card.

**The planner's brief comes first.** Before any on-screen text or captions are written, `engine/brief.py` matches
the video's transcript to a row of the pipeline's Notion content calendar (`notion.calendar`). The brief's
on-screen title, subtitle and data-card choice override Claude's; copy the brief marks as approved is used
verbatim for captions. After the Metricool draft is created, its link is written to that row and the row moves
to "In review". No match is fine: the draft is made as usual and flagged "no content-calendar entry matched".

**Brief updates go back through review.** Every 30 minutes `engine/revise.py` re-reads the brief of each
unpublished draft. If something that changes the video changed (title, subtitle, data card, edit notes), it posts
the next script version for approval. Once approved, the new render replaces the previous version (locally and in
the Drive ready folder) and is swapped into the existing Metricool draft, keeping the captions, networks and date
the reviewer set. Copy-only changes don't need a new version.

Status messages go to a macOS notification and, if `NOTIFY_CMD` is set, anywhere else (e.g. Hermes → Telegram).

## Layout

```
engine/            shared scripts (this repo)
render/            shared Remotion template (this repo)
pipelines/
  example/         copy this to start a pipeline (this repo)
  <name>/          pipeline.json, style-notes.md, local.env (NOT in this repo; own repo if shared)
workspace/<name>/  inbox, transcripts, database, drafts, renders (never committed)
local.env          this machine's settings (never committed)
```

Pipeline folders are private by default (`.gitignore`). To share one pipeline with a partner, make
`pipelines/<name>/` its own git repo and give them access to that one plus this engine repo.

## Set up on a new Mac

```sh
git clone <engine repo> content-studio && cd content-studio
./setup.sh                                   # tools: Python env, ffmpeg, Whisper, renderer; writes local.env
cp -R pipelines/example pipelines/<name>     # or: git clone <pipeline repo> pipelines/<name>
#   edit pipelines/<name>/pipeline.json      creator, sign-off, CTA rules, Drive folder names, theme
cp pipelines/example/local.env.example pipelines/<name>/local.env   # set DRIVE_ROOT
./setup.sh <name>                            # turns on the background watcher
```

Also needed: Google Drive for desktop signed in, and Claude Code signed in (run `claude` once). The
auto-editor uses Claude for titles and flags; without it, it falls back to first-sentence titles.

## Edit presets (`presets/`)

A preset is a named editing style a pipeline picks with `"preset": "<name>"`; anything the pipeline sets itself wins.

| Preset | Style |
|---|---|
| `tiktok-short-form` | TikTok / Reels / Shorts talking head: 1080×1920, voice-only, dead air cut, title + subtitle on screen, word-by-word captions (two short lines) in bold uppercase white with a black outline, the spoken word boxed in red, captions 0.15 s ahead of Whisper timing, optional data card for numbers. |

To make a new style, copy a preset file, change it, and point a pipeline at it.

## Pipeline config (`pipelines/<name>/pipeline.json`)

- `creator`: who's talking, to whom, how they sound. Claude reads it before titling every video.
- `product`, `cta_rules`, `signoff`: what to check for and flag.
- `drive.inbox` / `drive.ready`: folder names under the machine's `DRIVE_ROOT`.
- `photos`: optional iCloud Photos album route (`USE_PHOTOS=1` in the pipeline's `local.env`; slow).
- `preset`: the editing style (see above).
- `theme`: overrides on top of the preset: `font` (`Barlow`, `Montserrat`, an installed font, or `fontFile` in the
  pipeline folder), `italic`, `outline`, `outlineColor`, `accent`, `text`, `uppercase`, `titleTop`, `captionTop`.
- `notion.calendar`: the Notion data source (`collection://…`) of the content calendar; `notion.statuses`: which
  rows can match a new video. Needs the Notion connector available to headless `claude -p`.
- `caption_lead`: seconds to show each caption word ahead of the transcript timing (preset: 0.15).

`style-notes.md` holds plain-language editing rules ("titles under 30 characters", …). Feedback gets appended
there and applies to every future draft. Each draft records a `style_version` so results can be compared per version.

## The dashboard

`workspace/<name>/status.html` is a read-only file you can open at any time. With the model settings service installed
(`engine/install-model-controls.sh <name>`), the same view is the **Overview** tab of one private local dashboard, next
to Engineering approvals, Skill approvals and Models (each when the profile has it on). Open it by its private local
link, on this Mac only; see [docs/model-controls.md](docs/model-controls.md), "The dashboard's tabs".

## Day-to-day

```sh
bash engine/install-watcher.sh <name>            # start (survives restarts)
bash engine/install-watcher.sh <name> --remove   # stop
tail -f workspace/<name>/data/watch.log          # what it's doing
python3 engine/script.py <name> show src_xxx        # preview a video's pre-edit script (posts nothing)
python3 engine/script.py <name> version src_xxx --reason "..."  # post a new script version for review
python3 engine/script.py <name> check --ready-dir "<Drive ready folder>"  # read reviews now
python3 engine/autoedit.py <name> --only src_xxx # plan + render without review (manual use only)
python3 engine/brief.py <name> src_xxx --refresh  # see which Notion brief a video matches
python3 engine/revise.py <name> --ready-dir "<Drive ready folder>" --only src_xxx  # new script version if the brief changed
```

## Notes for this Mac (macOS 12, Intel, 2016)

- Node 22 via nvm; Remotion pinned to 4.0.250 (later versions need macOS 13+); TypeScript 5.x.
- `RENDER_BROWSER` = installed Chrome (Remotion's own headless browser crashes on macOS 12).
- A 45 s draft takes ~10 min to render here; a recent Mac is several times faster.
- Background jobs can't download online-only Drive files by default; `engine/fetch.py` handles that.

## Multi-post planner and pre-review checks

`engine/cuts.py` turns one talking-head (or voice-only) take into several short posts, each with its own Notion card,
script versions, render and Metricool draft (tracked as `<source id>#c<n>`). Optional `pipeline.json` keys:

- `speaker`: how scripts name the person on camera.
- `broll`: B-roll library rules (`current_days`, `min_shot_s`, shirtless opener / physique label, outfit match).
  The library lives in `workspace/<pipeline>/data/broll-library.json`; clips are fetched from `drive.broll`.
  The watcher tags new videos in the Drive B-roll folder into the library (`engine/broll.py`) before it writes
  scripts: exercise, outfit, shirtless and view, and each usable set (a coarse pass, then a 0.25 s pass at each
  start and end). Shirtless stretches never include another person. A clip still uploading waits; a failure is
  retried and after 3 tries goes to the Production log. Photos aren't tagged automatically.
- `cuts`: length limits, title rule, joins, ending, transitions, growth check, editorial lanes, holds.
- `hashtags`: a controlled roster (`core` pairs by audience + `topic` tags); scripts outside it are never posted.
- `audio`: `noisy_db` threshold and `on_camera_beat_s` (noisy takes show the speaker before B-roll; clips over a
  noisy talking head cross-fade in and out).
- `min_clip_s`: shortest time any shot may stay on screen.

Before a script reaches the reviewer, `script.py` runs its checks (no other person in shirtless ranges, label from
the file name, safe zones, timeline = duration, minimum shot length, hashtags, noisy-take beat) and lists them on the
card. Every script states where its payoff lands ("Payoff lands": the speaker's exact words in a kept scene with
timestamps, or footage the post actually uses). Code checks the quote and footage are really in the cut, then a
separate strict read checks the line delivers what the title promises (for a "why" title, the actual reason, not
context, the routine or reassurance). If it doesn't, no script is posted: the take is logged for the reviewer as
source material, not a finished clip, with a recording prompt for the missing line. Revisions are checked the same
way.
