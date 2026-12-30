# Changelog

All notable changes to KAISEN are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **SETS — named project workspaces.**  A set is a loadable bundle of
  projects: tag the 25 engine-speedup projects once, and from then on
  *entering* the set shows only them and stops everything outside it,
  **Start** launches the whole fleet at once, **Exit** stops it again —
  no more opening and starting projects one row at a time.  Membership
  is by TAGS (`project.json` gains `tags: [...]`): a project can belong
  to several sets, and untagged projects live in the default view,
  exactly as before.  New projects created while a set is active join it
  automatically (GUI, suggest, onboarding demo and KAI alike).  Every
  destructive step — entering a set that kills engines, exiting a
  running set, stopping a set, deleting a set — asks first: generations
  are slow and costly and are never killed without a warning.  Set
  definitions live in `sets.json` (gitignored, next to
  `engine_pool.json`); the active workspace survives restarts and the
  engine pool restores only inside it.  Full design: `docs/SETS.md`.

- **EXPORT / IMPORT — `.kaisen.zip` bundles for projects and sets.**  One
  portable file, one import path: the manifest carries the kind, so the
  same button/endpoint/command handles a single project and a whole set.
  `runs/` and `state.json` never travel; what else does is now an export
  OPTION (defaults below).  GUI: **Export** per project row and **⬇ Export
  set** on the set page both open a small options modal first; **⬆ Import** in the workspace bar.
  curl: `GET /api/projects/<id>/export`, `GET /api/sets/<sid>/export`,
  and `curl -T bundle.kaisen.zip http://host:port/api/import` (POST and
  PUT both take the raw bytes).  KAI: `EXPORT <id>` / `EXPORT SET <sid>
  [to <path>]` / `IMPORT <path>`.  Import NEVER overwrites — colliding
  ids are renamed `-2`, `-3`, … and every old → new mapping is reported;
  unsafe paths, oversized bundles and guardrail-blocked pipelines are
  rejected whole with nothing half-imported.  (`/api/import` takes raw
  zip bodies, so the dashboard app now accepts requests up to 512 MiB —
  aiohttp's 1 MiB default would reject a real export.)  A bundle now
  optionally carries the project's CURRENT BEST — everything `best/` holds
  plus `best/meta.json` (the champion's score/metrics/provenance from its
  `state.json`) — and its MEASURED baseline as `baseline.json` (the
  fitness/metrics recorded when the engine scored the baseline source)
  when one exists.  Export options, all default to the FULL export so bare
  GETs and KAI/curl behave as before: `GET /api/projects/<id>/export?include_best=1|0`
  (champion data), `include_baseline=1|0` (baseline source file + measured
  record; 0 = bare pipeline definition) and `baseline_measured=auto|yes|no`
  (`yes` rejects the export if any project has no measured baseline).
  Set exports inherit the same options for every member.  Import tolerates
  bundles with and without the payloads: old-style `.kaisen.zip` files
  import unchanged, and best data lands under the renamed id — never
  overwriting an existing best.

- **Endpoint rows edit in place with a full editor.**  The LLM-servers
  table's ✎ opens a one-labeled-grid editor under the edited row —
  every field the row can carry (label, type, url/base_url, model,
  tier, priority, max_concurrent, timeout, context_window, local),
  schema-driven from `SERVER_EDIT_FIELDS` so the editor and the
  validation can never disagree.  ✎ becomes ✓/✕ (apply / cancel);
  applying with unsaved changes warns, leaving the Settings tab while
  editing warns, and a type change re-decides locality (llama.cpp is
  probeable, openai/remote is not) unless the patch sets it
  explicitly.  Server-side: `POST /api/servers/update` merges the
  patch into the stored spec and rebuilds the Server in place — same
  id (it keys secrets, health and budgets), same active membership;
  a non-empty api_key is saved to the secrets store FIRST so the
  rebuilt Server resolves it by id, and a failed edit rolls the key
  back.  The old inline label-rename (✎ → text input) is gone.

- **On-the-fly goal editing and per-project set membership.** Project
  settings now includes a **Success goal** editor (metric, comparison,
  target, stop/ping/telegram actions) backed by
  `PUT /api/projects/{id}/goal`; changing or removing a goal clears its
  fired latch so it re-arms cleanly. A project row's **Manage sets…**
  action opens a multi-select set editor backed by
  `PUT /api/projects/{id}/sets`, which applies membership atomically
  without restarting the server — leaving the active running workspace
  stops the engine, joining one starts it. Adding members to a running
  set also boots them immediately. KAI gains the same controls:
  `SETS [<pid>]`, `SETS ADD <sid> <pid>...`, `SETS REMOVE <sid> <pid>...`,
  and `SETS SET <pid> <sid>[,<sid>...]|none`; `SUCCESS` goal edits now
  re-arm a fired goal. Documented in `docs/KAI.md` and `docs/SETS.md`.

- **Active workspace projects live-refresh.** The dashboard now polls the
  projects/sets payloads every 2s (and on focus/visibility return) and
  re-renders when project rows, tags, or set membership change. Projects
  added to or removed from the active set by KAI, the HTTP API, or another
  tab appear without reloading; unchanged engine ticks do not rebuild the
  project table.

### Fixed

- **No generation queue; pool-wide PARALLEL GENS target.** Waiting producers
  are lightweight slot waiters only — no generation number, prompt, session,
  or run directory is created until a slot is granted. When a slot is
  granted, KAISEN reads the CURRENT champion, builds the prompt, and sends
  immediately; a best result found while waiting is used by the next
  generation instead of a stale queued prompt. The dashboard PARALLEL GENS
  chip (pool-wide API call) now also sets a global active-generation target:
  lowering it never cancels running generations; no new generation starts
  while total active > target; after draining, fair level-fill resumes with
  `min(configured slots, target)` and the target persists in
 `engine_pool.json`. API comments, KAI docs, manual, README, dashboard
 wording, and regression tests updated.
- **Hashtag sharing is persisted and does not rejoin old generations every
  start.** The shared candidate pool, generation numbering and completed
  backfill marks are stored in `projects/.shared_pool.json` and reloaded on
  startup. Unchanged hashtag groups skip backfill/JOINING entirely; only a
  first join or a hashtag/code-identity change rescans history. Seen-hash
  writes are serialized across local dedupe and shared intake, inherited
  shared failures reserve their hashes immediately, and `shared_from`
  history hashes are reserved on backfill so an already-inherited failure
  cannot be joined again after a restart.

### Changed

- **The zero-time cheat is now impossible.**  A candidate that skips the
  work and PRINTS the metrics the harness parses crowned itself champion
  in rope-neox (empty kernels, hardcoded `decode_us=0.0` — 0.0 beats every
  honest time under lower-is-better).  `check_constraints` now rejects any
  lower-better TIME metric (unit us/ms/s) reading <= 0 outright.  The
  rope-neox cheat was demoted: the honest gen-8 champion (7.5 us) is best
  again and the goal latch the cheat fired was cleared.

- **Deactivating an endpoint kills its chats.**  Un-ticking an LLM server
  only stopped NEW requests — a generation already streaming on it kept
  running to completion, so deactivation looked like a no-op.  Removing a
  server does it too.

- **Editing an endpoint row no longer doubles its capacity.**  The row
  editor rebuilt the Server object without its detected-slot count or
  in-flight count; while old streams still ran on the old object, the new
  one accepted a fresh batch — the live view exploded with more chats
  than the box has slots.  Live state now carries over the rebuild.

- **The status-pill ▶/⏸/⏹ command the FLEET.**  They acted on the single
  selected engine, which made them look dead whenever another project was
  the one streaming.  They now start/resume/pause/stop every engine in
  the active workspace (the set's engines, or all untagged ones); ▶ with
  an empty pool starts the whole active set.

- **The NEVER-GIVE-UP rule — give-up prompts removed.**  Generation
  prompts used to offer "if you cannot improve it, output the current
  program unchanged" as an escape hatch.  That contradicts KAISEN's
  premise: every generation must ATTEMPT a concrete improvement, even
  when the task looks insurmountable.  The tiny/small/large tier boosts
  and the default `output_format` block now demand an attempt (while
  still requiring a valid, contract-honoring program).  Auto-built
  projects inherit the rule through those same defaults.  Documented in
  MANUAL §8.

- **Default dashboard port is now 8910** (was 8080).  Strata's server owns
  8080 on most dev boxes now; KAISEN yields.  `server.port` in `config.json`
  still overrides; existing configs keep whatever port they set.

- **Graphics rework — one type scale, quiet rows, honest topbar.**  The
  dashboard now runs on a single spacing/typography token set (4px grid,
  one `--fs-*` scale, one focus ring) instead of per-component one-offs.
  Project rows dropped their five text buttons: the row reads as one
  line, `✎` edit and the `⋮` menu (Export / Remove / Delete — destructive
  actions last and red) appear on hover or keyboard focus, and the row's
  ▶⏸⏹ trio is the only always-visible control.  The topbar is a real
  three-zone flex (brand · centered nav · status pill) — zones can no
  longer collide at narrow widths.  Long project and iteration tables
  scroll inside their pane with a sticky header, and every truncated
  label now carries its full text as a tooltip.
- **System/confirm modals read as warnings, not decoration.**  The title
  ("System Message") carried no information, and the actual message —
  which engines will die — was small muted gray.  The title is now an
  amber `⚠ WARNING` and the message body is larger, bold, full-contrast;
  modal body text (descriptions, labels, inputs) is bumped up a step.
  Muted gray is reserved for deactivated/disabled text, never for info.

- **Project rows carry the pill's engine controls.**  The state LED is
  gone: each row now shows the status pill's own trio — ▶ ⏸ ⏹ — same
  icons, same lit-language: play glows while the engine runs, pause
  glows while it is paused or draining (▶ then cancels the pause), and
  stop glows whenever the engine is NOT producing — opened-but-stopped
  or fully closed, exactly like the pill on SYSTEM READY.  ▶ starts the
  engine into the current runs without opening the project.  ⏹ is
  idempotent: a press when nothing runs is a silent no-op, and
  `/api/engine/stop` with a `project_id` that is not in the pool
  answers `ok` instead of 400.  The rows follow the pool within a
  second even when KAI or curl move it behind the dashboard's back.

- **The opened project's row chip says OPEN, not ACTIVE.**  "ACTIVE"
  read as "its engine is running" — but the chip only marks which
  project the dashboard is showing, and the trio already says the
  engine's state.  The chip now says OPEN and its tooltip points at
  the trio for engine state.

 ### Fixed

- **Hashtags for sharing generations between same-code projects.**
  Optional `hashtags` in project specs, an optional field in Project
  settings (with quiet chips in project rows), `PUT
  /api/projects/{pid}/hashtags`, and KAI `HASHTAGS [<pid>]` / `HASHTAGS
  SET`. A valid generated candidate is published to a shared pool keyed by
  hashtag + code identity (baseline + build harness); sibling projects with
  the same hashtag and identity each evaluate it once under their own
  prompt, constraints and goal, recording `shared_from` provenance. No
  hashtags means no behavior change. Shared generation numbers are
  group-wide; semantic-equal code (Kaisen `semantic_hash`) is one
  generation, re-publishing does not add a second entry, and historical
  runs are backfilled when hashtags are added. Build/verify/score/no-score
  failures are shared and inherited without re-running; constraint
  violations are re-evaluated under each receiver's own constraints. The
  engine shows a transient **JOINING** state only during this
  dedupe/backfill pass. Hashtag edits, prompts, constraints and goals all
  apply without a server restart.

- **Per-project prompt output format override.** A project can override the
  built-in prompt blocks by placing `<name>.md` in `prompts/blocks/` and can
  set `prompts.generation_boost` to replace the hardcoded full-program tail.
  This enables unified-diff projects (small focused patches applied to a
  fixed baseline) instead of forcing models to reproduce huge files and
  lookup tables.
- **Pending worker jobs survive a crash or server restart.** Submitted jobs
  are journaled under `projects/<id>/pending_jobs.json` and removed only
  after their result is applied; restarting KAISEN re-submits untested
  journal entries and recovers orphaned untested `runs/gen_*/candidate.*`
  directories on a background thread, so a queued/partially evaluated
  generation is not lost or turned into a bogus `score_fail`. Explicit Stop
  still cancels and clears its pending entries. `run_subprocess` now also
  reports actual elapsed timeout seconds instead of `0s`.
- **Standard generations and the worker pool stay fair at runtime.** Every
  running project shares all configured LLM slots using floor/ceil fair
  share, including explicit `parallel_gens` (13 slots across 8 projects =
  2×5 + 1×3, never one project taking all slots before others start). Freshly
  restored engines count during a short startup grace; projects busy on
  shared worker candidates do not hold slots empty, so extras cascade to the
  remaining waiting projects. The worker pool is shared across every project;
  per-project caps/reserves are opt-in only. Kaisen also has a process-wide
  worker-pool pump thread with stale hand-out recovery, so an engine-side
  stall or lost result cannot freeze all background workers again.
- **Scores and metrics are rendered cleanly without changing their values.**
  The dashboard formatter no longer switches large scores to scientific
  notation or prints four/five fractional digits; integer-valued numbers
  render as integers, non-integers keep at most 3 decimals with trailing
  zeros trimmed, and all score display paths (fitness KPI, project best,
  fleet, iteration table, metric cards, score chart) use it. Engine logs,
  notifications and KAI text use the same display rule; stored fitness,
  metrics, API values and scoring still retain full precision. The score
  histogram now fits its vertical range to the actual score window instead
  of zero/4x-best, so small improvements are visible instead of flat bars.

- **Shared worker pool could deadlock when a result handler re-submitted
  work.** `WorkerPool.pump()` ran project result callbacks inline. A
  callback could fall back to another candidate and call `submit()`, which
  blocks at the global worker cap waiting for a hand-out to finish — while
  the pump thread was the only path draining results and releasing those
  hand-outs. Workers went idle with stale hand-outs, queued jobs froze,
  and no new LLM requests started. Result callbacks now run on a dedicated
  `kaisen-worker-callbacks` thread; `pump()` only performs bookkeeping and
  enqueues callbacks.

- **Long source files were truncated in the champion prompt.** The prompt
  builder always sliced the last 30,000 characters, so files such as a
  59 KB model header lost their includes and produced invalid candidates.
  `data.code_char_limit` now controls the limit per project (default
  30,000) and is also honored by the repair path.

- **Project guardrails rejected the fixed production baseline.** The
  danger scanner now accepts a per-project `guardrails.allow_extra`
  allowlist, so baseline API calls such as temp-file `unlink(` / `system(`
  do not reject every candidate.

- **Generic goal expansion could contradict explicit targets.** The
  automatic SPEED/MEMORY directive appender now skips goals that already
  state explicit `target`/`goal` constraints.

- **The pill told the truth about a mixed engine pool.**  With several
  engines in different states the label collapsed to "SYSTEM — N
  engines" (hiding that two of three were stopped) and the LED plus the
  STATUS detail read the SELECTED engine's state — a pool running two
  projects and showing a stopped one looked red.  `/api/active` now
  carries `pool`: counts of every engine state plus the queued total,
  computed once server-side; the pill renders them — "SYSTEM — 2
  RUNNING · 1 PAUSED", green while anything runs or drains, red only on
  evidence (a dead server, or the WHOLE pool halted), yellow when
  everything is merely paused.  The trio mirrors the pool too: play lit
  while ANY engine runs, stop lit only when ALL are halted.  A single
  engine keeps its old, more precise label.

- **The live view drew un-dispatched generations as chats and called it
  "WAITING FOR A FREE LLM SLOT".**  A chat is a STREAM: a generation the pool
  has not dispatched has produced nothing, so a card with a "waiting for
  first token" body claimed a state a chat cannot be in.  The modal now draws
  only streaming chats and reports the rest as a count — "N generation(s) not
  started — the pool is at capacity".

- **The live view hides the model's thinking — thinking is a token too.**  A
  hybrid model streams its plan before the answer; the live window rendered
  the two as one undifferentiated blob (or, while the plan was all there
  was, looked like a stalled chat).  The session now records where the
  thinking stops and the answer starts — from the separated
  `delta.reasoning_content` channel when the server has one, and
  retroactively from the close marker when the plan arrives inline (llama.cpp
  `reasoning_format=none`, which is what the local Ternary-Bonsai boxes
  report) — and the live view prints the thinking in gray, ahead of the
  answer.

- **The non-streaming OpenAI path did not strip inline reasoning.**  A
  llama.cpp server with no `reasoning_format` set (the default) delivers a
  hybrid model's thinking INSIDE `content` — `<think>…</think>answer` — and
  the Qwen-family models now on the local boxes do exactly that.  The
  streaming path (what generations use) already stripped it and live runs
  are clean, but the non-stream path — which serves agent/lesson calls —
  returned the thinking as part of the answer.  Both OpenAI and `remote`
  replies go through `strip_reasoning` now, like every other path.

- **The new-best message names its project.**  The channel is pool-wide
  (one bot, every project), so `🏆 NEW BEST (gen 262)` did not say which run
  had improved — it now leads with the project:
  `🏆 NEW BEST — <project> (gen N): fitness=…`, like the goal ping.

- **The GUI called "waiting for an LLM slot" a queue.**  `/api/llm/status`
  reported the parked producers as `queued` and the SYSTEM line printed
  `· 366 queued` — a healthy, fully busy pool reading as 366 backed-up
  generations.  Waiting for a slot is the NORMAL state; a queue is work
  waiting for a free WORKER.  The field is `waiting_for_slot` now, the
  SYSTEM line's queue is the pool's real FIFO (finished generations waiting
  for a worker), and the pool chip counts only what is waiting, not what is
  already running.

- **`LLM PIPELINES` mixed two units in one unlabelled ratio.**  The first
  number counted this pool's pipelines (running engines only) and the
  parenthetical counted requests in flight across the servers, so a paused
  pool printed `0/12 (3 in flight)` — which reads as a contradiction and
  hides both facts.  Each number is labelled now:
  `LLM PIPELINES x/y active (z/y slots in flight)`.

- **"🏆 NEW BEST" is sent only when a GENERATION wins, and is no longer
  pinned.**  A baseline (and its re-evaluation after a restart) is the
  pipeline verifying code the run did not produce: it still becomes the
  champion, but announcing it as a new best claimed progress that did not
  happen — and the pin kept that claim at the top of the chat.  The engine
  log now says `baseline —` / `baseline re-evaluated —` instead of implying
  a generation won.

- **Runtime sizing now survives a restart.** Parallel generations and the
  worker-pool size were runtime-only: `engine_pool.json` recorded a project's
  `parallel_gens` and nothing else, so a size set by KAI (`RUN WITH k`) or by
  the dashboard chips reverted to the project's STARTUP defaults on the next
  boot — and the GUI could report one number while a different one was
  actually running (the pool-wide parallel-gens chip was fed the SELECTED
  project's value, so an agent's `RUN WITH 6` elsewhere made the chip lie).
  The pool file now records the whole running configuration — per project
  `parallel_gens`, `max_parallel`, `reserve`, `max_workers`,
  `reserve_workers`, plus the process-wide worker count — and the restore
  path re-applies it after the engines boot.  Resizing the pool also no
  longer requires a running project: `POST /api/engine/workers` with just
  `count` resizes (and remembers) the process-wide pool.
- **The Telegram bot token and chat id no longer live in `config.json`.**
  They were read from — and written back to — config.json, the file the
  framework ships an example of.  Both now go to `secrets.json` (0600,
  gitignored), env-first (`KAISEN_TG_TOKEN` / `KAISEN_TG_CHAT_ID`), values
  an older install left behind are migrated out of config.json at startup,
  and the API only ever returns masks plus their source, so the GUI can never
  read the secrets back.

### Added

- **A Check button for the Telegram token** (Settings → Telegram): it asks
  Telegram's `getMe` ON DEMAND — once, when clicked, not on every keystroke
  — and answers `✔ works — @your_bot` or Telegram's own error.  It verifies
  only: the token is saved by **Apply Changes**, and leaving Settings with
  unsaved edits now asks first (*Apply & leave* / *Discard & leave* /
  *Stay* — plus the browser's own prompt if you close or reload the tab).
  It can also validate the *stored* token without the GUI ever knowing it.
  The chat id is masked in the UI exactly like the token.
- **KAI can arm a goal and its Telegram message.**  `SUCCESS` shows the
  project's goal (criterion, actions, message, attachments, and
  `MET gen N on <date>` once it fired); `SUCCESS <metric> <op> <value> [THEN
  a,b]` sets it; `SUCCESS MESSAGE` + lines + `END` writes the custom message
  (`SUCCESS MESSAGE <text>` for one line, and a block never swallows the
  commands that follow it); `SUCCESS ATTACH champion,llm_output,prompt`;
  `SUCCESS CLEAR` drops message + attachments; `SUCCESS OFF` removes the
  goal.  Everything is validated server-side, so a bad variable returns
  `ERR …` listing what is available instead of sending a message with blank
  spots.  `TELEGRAM STATUS|LOAD|CHECK|CHAT <id>` covers the channel from a
  session — `LOAD` imports `KAISEN_TG_TOKEN` into secrets.json, and
  `TELEGRAM TOKEN …` is refused on purpose so a secret never lands in a
  session transcript.
- **`Load from env` beside the Telegram token field** (Settings): it appears
  when `KAISEN_TG_TOKEN` is set and copies the token into secrets.json so it
  keeps working once the variable is gone — the value is never shown in the
  browser.  The field is labelled simply `Bot token`, with one short yellow
  note saying where the token in effect comes from.
- **`telegram` goal action — your own message, with attachments.**  A goal
  may carry a multi-line `message` with `{variables}`
  (`{project}`, `{goal}`, `{seen}`, `{generation}`, `{datetime}`,
  `{fitness}`, `{metrics}`, `{detail}`, `{actions}`, …) and an `attach` list
  (`champion`, `llm_output`, `prompt`).  Unknown variables or attachments
  fail spec validation; missing files are skipped; the message is sent
  before any `stop` action, so the news never waits on teardown.
- **Goal filter, goal date and goal sort in the projects list.**  A
  `🎯 GOAL` chip filters the list down to the projects that reached their
  goal (with the count on the chip), a **Goal** column shows *when* — the
  date, the time and the generation that reached it (`Sep 17 05:08 PM gen
  147`, full timestamp in the tooltip) — and the sort selector orders the
  list by that moment (newest / oldest).  The date is when the evaluation
  that met the goal was applied; it lives in the project's state, so it
  survives restarts, and KAI `SPEC` prints it too
  (`[MET gen 147 @ 2026-09-17 17:08]`).
- **`WORKERS` in KAI** — `WORKERS <n> [ON <pid>]` resizes the shared worker
  pool from an agent session (same knob as the dashboard's worker chip) and
  the size is remembered; with no `<n>` it reports the size and the
  project's job limits.
- **The GUI shows startup vs running.**  The parallel-gens chip is fed the
  pool's spread (`1–4` when projects disagree) instead of one project's
  number, and the "startup" fields in project settings and Settings →
  General show `now: N` when the running value differs from the startup one.
- **A yellow `GOAL!` pill in the projects list.** A project whose champion
  reached its success goal is DONE — the engine stopped it and it is not
  resumed on the next start — and now says so at a glance, beside the green
  `ACTIVE` chip, with the criterion and the generation it was reached in the
  tooltip.  `/api/projects` carries each project's `goal` (`when`, `then`,
  `met`, `met_generation`, `detail`) read from its own `state.json`, so the
  pill survives restarts and shows even for projects whose engine is no
  longer in the pool.  Yellow on purpose: green marks the selected project,
  yellow marks a finished one.

## [KAISEN 0.1.10-alpha (goals: a project can be DONE)] — 2026-09-17

### Added

- **Project goals — stop the project when it is done.** A spec may now
  declare a success criterion plus what to do when it is met:

  ```json
  "goal": {"when": {"metric": "proved_open", "op": ">=", "value": 2},
           "then": ["stop", "ping"]}
  ```

  `when` compares one metric — any metric declared in `metrics`, or the
  reserved `fitness` / `generation` — against a target; `then` defaults to
  `["stop", "ping"]`.  The check runs after every applied evaluation (the
  baseline included) against the **champion**, so a lucky non-champion
  candidate cannot end the run, and a goal the baseline already satisfies
  stops immediately instead of burning a budget.  `stop` cancels the
  in-flight streams, releases the project's worker registration and latches
  the goal in `state.json`, so the next start does **not** resume a finished
  project; `ping` writes the engine log line + a `goal_met` history row and
  sends the Telegram message when that channel is enabled (before the stop,
  so the news never waits on teardown).  The latch is keyed by a signature of
  the goal: it fires once per goal, and **editing the goal re-arms** the
  project.  An unmeasured metric is simply not met — never an error.  Action
  names are validated against a registry, so a typo (`"notify"`) fails the
  spec loudly instead of silently disarming the stop.  Surfaced in
  `GET /api/active` (each pool row carries `goal`) and in KAI `SPEC`
  (`SUCCESS <metric> <op> <value> THEN <actions> [MET gen N]`), and
  documented in §5/§8/§16/§20 of the manual plus `docs/KAI.md` (success
  goals vs run budgets).

## [KAISEN 0.1.9-alpha (fork isolation + live view truth)] — 2026-09-17

### Fixed

- **A generation abandoned by a retry/pause kept burning a box's slot.**
  Worker processes are forked, and a fork inherits *every* open fd — including
  the HTTP sockets of the streams the parent is reading.  When an engine
  abandoned a generation (retry, nodata timeout, Stop/Pause) the parent closed
  its response, but the forked worker still held a copy of the connection, so
  llama.cpp never saw the client leave and kept decoding the abandoned request
  into a socket nobody read.  That zombie owned the box's slot (a single-slot
  server queues the next request behind it), so the NEXT generation sent there
  sat at zero tokens and never left "prefill" in the live view while the box's
  own tps counter looked healthy — a stalled engine with no error anywhere.
  Forked children now drop inherited sockets at fork (pipes are untouched, the
  pool still talks to its workers), so an abandoned stream aborts on the box
  immediately.
- **The live stream window showed nothing while other projects streamed.**
  `/api/llm/live` read only the SELECTED engine's chats, while the pill
  aggregated every engine — so with several projects running the modal sat
  empty (and its tps read 0) even though generations were streaming
  elsewhere.  It is pool-wide now, like the pill, and each chat names its
  project when the pool has more than one engine.
- **Pill tps was a wall-clock average with a 1 s floor.** It ramped up from
  ~1 (`1.0`, `6.0`, `13.0`, `20.0` …) and was simply wrong for a short
  generation: 40 tokens in 0.5 s read as 40 tok/s instead of 80.  TPS is now
  measured over a 3-second WINDOW, so it shows the rate that is happening
  now (a stall drops it immediately) and reports `0.0` until a real window
  exists rather than inventing a number.
- **One aborted stream exiled a healthy endpoint.** Any `stream` error
  marked the server offline, and it stayed out of routing until the periodic
  reprobe (30 s by default) — during which every pipeline waited: empty live
  view, 0 tps, generations frozen.  Now a `connection` error still means
  offline, but a stream that dies mid-response is tolerated once (it is
  usually our own Stop/Pause aborting it) and only exiles the endpoint when
  it repeats; a confirmed call clears the streak.
- **A stalled pool re-probes on demand.** When no endpoint is usable
  (all offline/banned/disabled) the pick path fires an immediate, rate
  limited reprobe instead of waiting out the periodic cycle — measured
  recovery after a box comes back: **1.3 s** (was up to 30 s).  The live
  view names the state instead of looking broken: `WAITING FOR A FREE LLM
  SLOT` vs `NO USABLE LLM SERVER — offline/banned; probing again
  automatically`.

### Changed

- **Generations are never queued; worker jobs are, and fairly.** The
  producer used to pause whenever the shared job backlog passed
  `workers.queue_size` — a queue in front of generations, which is
  nonsense for a zero-second decision.  The gate is gone: producers keep
  generating, and the only thing that queues is the worker JOB they
  produce.  The queue moved from the raw FIFO pipe into the pool itself,
  so jobs are handed to free workers **in rotation between the projects
  that have work waiting** — the same fairness the LLM pool gives
  generations — instead of one project draining the whole backlog first.
  The backlog is bounded by the TOTAL worker allowance
  (`workers.max_count`, queued + running, never per project), so
  `workers.queue_size` is gone from the config, the settings panel and
  the docs; `/api/workers` reports the live queue, the dashboard's worker
  chip shows `workers: − N +` with `q queued/allowance`, and each engine
  row summarises how the project uses both pools (gens/cap/reserved,
  jobs running+queued/cap/reserved).

### Added

- **`engine.max_workers: N`** (optional) — the most of this project's
  jobs that may RUN at once (a machine-load cap; the project's jobs still
  queue freely, so it never throttles generation).
- **`engine.reserve_workers: K`** (optional) — jobs GUARANTEED to this
  project: served without waiting for its turn in the rotation.
  Both are settable at runtime through `POST /api/engine/workers`
  (`{"project_id", "count"?, "max_workers"?, "reserve_workers"?}`), and
  the server exposes the scheduler state (`queued`, `running`, `order`,
  `limits`, `total`, `cap`).

### Removed

- **The Swarm feature is gone — the shared pool + KAI already drive many
  endpoints.** Swarm was a second, redundant parallel-LLM layer on top of
  the endpoint pool: a coordinator module with three job kinds, four
  `/api/swarm*` endpoints, five prompt builders, the KAI `FORGE` command
  (and its `SMITH`/`DRAFTS` aliases), the topbar `⚡ Swarm` button with its
  modal, and the swarm JS/CSS.  Removed end to end: `kaisen/swarm.py`,
  the coordinator + routes + handlers, `promptlib.swarm_*`,
  `cmd_forge`/FORGE help/aliases, the UI button/modal/state/renderers, the
  `.swarm-*`/`.sw-*` styles, the FORGE tests, and the README/MANUAL/KAI
  documentation (the MANUAL renumbered, cross-references included).  What
  replaces it is what already existed: `parallel_gens` generations for a
  project and KAI's `RUN … WITH <k>` share every configured endpoint
  through the round-robin pool, which scales to hundreds of servers (see
  `tests/test_routing.py::test_pool_scales_to_hundreds_of_endpoints`).

- **"Tell KAISEN…" (the Ctrl+K command palette) is gone.** The
  natural-language config agent is purged end to end: the topbar nav
  entry, the palette modal, its JS (`openPalette`/`submitPalette`/
  `undoLastChange`, the Ctrl+K keybinding) and CSS, the
  `POST /api/config-agent` endpoint with its handler, and the
  `config_agent_prompt` / `CONFIG_AGENT_ACTIONS` prompt machinery.  The
  pieces it shared stay exactly as they were: theme presets
  (`ACCENT_PRESETS`), UI prefs, the project agent, and the snapshot store
  that Settings → Snapshots, the project agent and KAI use.

- **`multi` is now `parallel_gens` — "parallel generations" everywhere.**
  One word, one meaning: how many generations of a project may stream at
  once.  The old spelling is gone with no aliases: project spec
  `engine.parallel_gens`, CLI `--parallel-gens`, config
  `engine.default_parallel_gens`, API
  `POST /api/engine/parallel_gens`, snapshot key `parallel_gens`,
  `engine_pool.json` field `parallel_gens`, `set_parallel_gens()` on the
  engine, and the dashboard chip/ids (`parallel-gens-chip`,
  `parallel-gens-count`, `pj-parallel-gens`).  The KAI grammar is
  unchanged (`RUN <pid> WITH <k>`), and the multi-ENGINE helpers that only
  meant "several projects" are named for that now (`_wait_all`, the pool
  route fixtures).

- **The endpoint pool is SHARED by default — reservations are opt-in.**
  Slots used to be reserved per pipeline and held for the pipeline's whole
  life: a project that started first parked on every slot it could reach
  and kept them between its own generations, so the projects behind it
  queued while the pool sat idle, and 6 generations over 6 boxes landed
  3+3 on two of them.  Now a slot is granted for ONE generation and
  released when the stream ends, and a service queue rotates between the
  projects that have generations waiting — generations alternate between
  projects instead of one project taking the pool.  NOTHING is capped per
  project: one project with `parallel_gens: 6` and six endpoints runs six
  generations at once, and ten projects on six endpoints rotate.  A freed
  slot is streamed on immediately (no queued work next to idle slots), a
  turn that cannot be used (skill/tier filters, own cap) is spent rather
  than held, and `acquire()` keeps every endpoint at its real capacity
  (`min(max_concurrent, /slots count)`).

### Added

- **`engine.max_parallel: N`** (optional) — spend cap: the most
  generations of THIS project in flight at once.  Absent = no cap.
- **`engine.reserve: true`** (optional) — reservation: this project HOLDS
  its endpoints across generations so its pipelines always have a server,
  and other projects cannot take those slots.  Default: false, the pool
  stays shared.  Both are settable at runtime through
  `POST /api/engine/parallel_gens`, and the orchestrator status now exposes
  `service_queue`, `reserved_slots` and `live_generations` for the
  dashboard/telemetry.  Reset points only when the project asks for them;
  affinity (a generation returning to the endpoint that holds its KV)
  applies whenever the endpoint is free.

## [KAISEN 0.1.8-alpha (worker resize keeps the queue)] — 2026-09-10

Adding or erasing workers must never touch queued jobs.

### Fixed

- **Killing a busy worker destroyed its in-flight job.** The worker was
  terminated mid-pipeline with no result delivered, so the job it had
  pulled vanished and the owning engine's `_in_flight` entry never
  resolved — after a resize the queue looked empty and stopped moving.
  Worker removal is now GRACEFUL: the worker is signalled to retire,
  finishes its current job (the result is delivered normally), and only
  then exits (`WORKER_RETIRE_TIMEOUT` grace before terminate fallback).
  A forced kill (`Kill Worker`, shrink) instead RE-QUEUES the held job
  with the SAME `job_id` — the pool keeps a payload copy per submitted
  job and tracks which job each worker holds via its `starting` progress
  message — so the engine resolves the same generation when it completes.
- **Crashed workers dropped their jobs too.** The self-heal in
  `worker_count()` now re-queues a dead worker's held job before
  respawning the replacement.
- **Shrinking the pool lost everything it held.** `shrink_to` /
  `set_workers` route through the lossless removal, so resizing to zero
  leaves every job (queued or held) waiting in the queue for the next
  worker.
- Adding workers was already lossless (spawn-only) and stays that way.

### Added

- Regression tests `tests/test_worker_resize_queue.py`: real worker
  subprocesses against a sleeping build harness prove add / kill-busy /
  graceful-erase / erase-idle / shrink-to-zero / SIGKILL-crash all keep
  every submitted job deliverable.

## [KAISEN 0.1.8-alpha (projects view)] — 2026-09-10

The Projects view is a real data table now.

### Changed

- **One informative row per project** in a sticky-header table: engine
  state dot, name + id + truncated description, language chip, engine
  cell (state, generation, multi, autofix caps), best metrics with
  units, rolling valid rate, and compact never-overflowing actions
  (Open / Edit / Stop / Delete).  Row click opens the project; running
  projects sort first.
- **Search bar** filters by name or id as you type, with a live
  `N of M projects` counter.
- **Language filter** is a combobox with its OWN search box: type to
  narrow the language list (with per-language counts) and pick one.
- `/api/projects` entries now carry `language` (and metric schemas) —
  the table's filter source.

## [KAISEN 0.1.8-alpha (pill truthfulness + LLM request queue)] — 2026-09-10

The status pill now tells the truth about every model, and more requests
than LLM slots queue instead of piling onto the boxes.

### Fixed

- **Ghost sessions polluted the pill.** Any producer failure that was not
  `ServerError`/`GenerationCancelled` escaped to the outer catch-all
  WITHOUT `session.finish()` — the session stayed `generating` forever,
  bound to its last server, with a FROZEN tps.  Dozens accumulated
  (28 on one box) and the pill summed their stale tps into "random"
  per-server numbers.  The producer now finishes the session in a
  `finally` guard on EVERY path.
- **tps was not the generation's speed.** `Session.tps` was tokens /
  wall-time-since-session-creation — the queue wait and prefill were
  counted, so the number depended on how long the pipeline waited for a
  free slot.  It is now the REAL decode rate: tokens / time since the
  first token (queue wait excluded, first-token denominator floored).
- **Sessions stayed bound through retry waits.** A failed stream kept
  the session bound to the failed server for the WHOLE retry wait
  (minutes in a deep queue), counting toward that server's row with its
  frozen tps — the actual source of the "random" pill numbers and the
  phantom `live` counts.  `server_id` now means "streaming RIGHT NOW":
  the orchestrator un-binds the session the moment an attempt ends
  (`finally`), and the producer's `finish(server_id=...)` re-binds the
  finished display afterwards.
- **Yellow-when-green LED.** The pill row required `tps > 0` for the
  streaming (green) state, so a server genuinely working during prefill
  flashed yellow with "0.0 tps".  The backend now reports `streaming`
  for ANY bound, generating session (prefill included), and the row LED
  follows it; the stats line shows `prefill` instead of a misleading
  `0.0 tps`.
- **The pool label hid the tps.** With several engines the pill always
  showed `SYSTEM — N engines`, dropping the live tps entirely.  It now
  shows `SYSTEM — N engines · X TPS · Y queued`.

### Changed

- **Every engine owned a PRIVATE orchestrator — the root cause.** The
  engine-pool restore (and the engine-start API) built one
  `ModelOrchestrator` per engine, so N engines had N independent
  acquire gates, Server objects and cap-fill reservation pools.  Each
  gate allowed `max_concurrent` requests per box — 29 engines could
  legally open 29 streams on a 1-slot box (the box then queues them
  internally: the "llama.cpp is working but I see no stream" symptom) —
  and the pill mixed one engine's private counters with every engine's
  sessions.  Now ONE process-wide orchestrator is shared by all engines
  (`_shared_orchestrator()`), exactly like the shared worker pool: the
  FIFO wait queue and the per-box capacity are global truths.
- **Requests queue like the workers.** `_acquire_server` waiters park
  on a FIFO condition queue woken the moment a slot frees (`release()`
  notifies), instead of every pipeline polling on its own 1s timer.
  With the shared orchestrator, more requests than LLM slots now QUEUE
  (the pill shows `· N queued`) instead of piling onto the boxes.
- **`/api/llm/status` rows** carry `streaming` (bound-generating),
  `queued` (waiters), `acquired` (server-side acquire counter) and
  `detected_slots` — the pill and KAI now report reality, and a leak is
  visible as an `acquired`/`inflight` mismatch.
- Regression tests: `tests/test_pill_stats.py` (decode-rate tps, ghost
  prevention, FIFO wait queue, cancel wake-up) + the row contract in
  `tests/test_server_api.py`.

## [KAISEN 0.1.8-alpha (deepwork)] — 2026-09-10

Deepwork fixed, made generic over any project, and hard-guardrailed.

### Fixed

- **The loop never worked.** The prompt advertised `{YELOOK}`/`{READ}`
  placeholders that were never substituted with the real tool codes, and
  the command parser matched single letters inside words — every
  "Rationale: ..." line phantom-triggered a bogus READ (the `r` in
  "Rationale"), the read counter filled with junk, `min_reads` was never
  genuinely met, and the loop burned 50 turns into
  "DEEPWORK TIMEOUT — no memo produced".
- **Hardcoded assumptions dropped.** The listing showed a hardcoded
  "generation fitness" pair and the latest-N rows regardless of what the
  harness reports; the reader hardcoded `candidate.<ext>` paths. Both
  are now data-driven: columns come from the real results store, the
  sort respects the metric direction (lower-is-better projects no longer
  list their WORST generations as "top"), and the reader finds the
  candidate source generically by the project's extension.
- **pandas 3 compatibility.** `to_numeric(errors="ignore")` was removed
  in pandas 3.0, so the query tool raised on this machine; it now
  coerces and keeps fully-numeric columns numeric.

### Changed

- **One consistent command language** (`LIST` / `READ` / `DIFF` /
  `PANDAS` / `LESSON` / `MEMO`), the same names in the prompt, the
  parser, and the tool map. `DIFF` is new: a cheap unified diff vs the
  champion to choose WHAT to study before a full `READ`.
- **Small-model tolerance.** A REAL gpt-oss-20b session showed what the
  loop must survive: the model writes "Let's do LIST 5." and then
  hijacks its own reply into its native tool-call channel, never
  emitting a bare command line.  The parser therefore finds commands
  ANYWHERE in the reply (final channel first, then the prose before the
  marker burst), tolerates any case, `LIST: 10`, `READ-42`,
  `gen 43`, trailing punctuation/prose; commands bundled in the same
  reply as the memo still execute before the memo is judged; only
  successful READs count toward `min_reads`.  Junk matches are harmless
  by design: every tool validates its own arguments (failed READs never
  count), so loose extraction cannot be turned into a capability.
- **Profoundly guardrailed.** The fixed tool set is the ONLY thing the
  agent can do. Generation arguments resolve to run folders only —
  paths (`../`, `..`) never pass. The pandas tool runs expression-only
  ASTs with no builtins, no modules in scope (the old namespace exposed
  `os` and `pd`), and an explicit deny-list of file-I/O and string-eval
  methods (`to_*`, `read_*`, `df.query`/`df.eval`, `plot`, dunders).
- **Real briefing.** The session brief carries the project language,
  goal, metric schema with directions (the acceptance criteria), the
  champion, and the last rows — generically built for any project.
- Regression tests: `tests/test_deepwork.py` (20) covering parsing,
  tolerance, memo/read contract, direction-aware listing, source
  finding, and the pandas guardrails.

## [KAISEN 0.1.8-alpha (shared worker pool)] — 2026-09-10

One worker pool for the whole process — every project's jobs drain one
FIFO queue.

### Changed

- **Workers are shared across projects** (like the LLM orchestrator).
  Before, each engine owned its own `WorkerPool` and its own worker
  processes — N running projects meant N×workers, so a wide campaign
  could exhaust the machine ("20 projects × 4 workers = 80 processes").
  Now one process-wide pool (`get_worker_pool()`) holds a fixed worker
  set (config `workers.default_count`, global ceiling
  `workers.max_count`); every engine submits to the SAME FIFO queue and
  workers drain it in submission order.  A project's `engine.workers` is
  a MINIMUM the pool grows to, never a per-project process budget.
- **Jobs carry `project_id` + `registry_root`** — workers resolve the
  right project per job (temp projects stay isolated under `temp/`).
  Results/progress route back to the owning engine by project id; a
  stopped engine unregisters its handlers and its stragglers are
  dropped, while OTHER projects' workers keep running untouched.
- **Backpressure is global.** Producers pause when the SHARED queue
  depth hits `workers.queue_size` — one bounded backlog regardless of
  how many engines are submitting.
- **Worker telemetry names the project.** Each worker card now shows
  the project it is serving right now (live from the worker's progress
  messages), so a shared pool stays readable at a glance.
- `POST /api/engine/workers` resizes the shared pool (docstring
  updated). Regression tests in `tests/test_shared_pool.py`: singleton
  identity, N engines → one pool (no multiplication), per-project
  result routing, job context tagging, worker project attribution.

## [KAISEN 0.1.8-alpha (cap-fill allocation)] — 2026-09-09

`multi` pipelines fill the model pool across endpoints — priority-first,
up to each endpoint's REAL concurrency.

### Added

- **Global cap-fill allocator.** An engine's `multi` pipelines hold
  sticky endpoint reservations, assigned by filling the highest-priority
  endpoint up to its capacity before descending to the next priority
  bracket (`multi=5`, caps `(3,1,1)` → 3/1/1). A slow lower-priority box
  (qwen) is used once the higher brackets are genuinely full — no longer
  starved to ~1 lifetime request because per-request picks always found a
  free gpt-oss slot. Keyed by `(engine, pipeline_id)`; the reservation
  survives across generations and is released on engine stop / pause /
  `multi` shrink.
- **The cap is REAL, not configured.** Capacity =
  `min(max_concurrent, detected llama.cpp /slots count)`; if the real
  slot count is learned after reservations were made (config 6, box has
  2), the excess reservations are evicted (newest first) on the next pick
  and reassigned down the bracket — a pipeline can never waste generations
  queueing invisibly behind slots that do not exist.
- **Transient saturation waits, never over-subscribes.** A healthy-but-
  busy held endpoint makes the pipeline wait with its reservation kept;
  when every endpoint's quota is full a new pipeline waits instead of an
  acquire-only fallback that would queue invisibly.
- Plain callers (repair/suggest/deepwork, no pipeline key) keep the old
  per-request pick. Regression tests in `tests/test_routing.py`
  (fill order, stickiness, offline reassignment, slot-shrink rebalance,
  wait-not-oversubscribe, release on stop).

## [KAISEN 0.1.8-alpha (routing balance)] — 2026-09-09

The model pool fills every slot instead of hammering the fastest box.

### Fixed

- **Routing no longer starves same-priority peers.** The latency guard
  (`_slowness`, "prefer the box with a fast measured average") was a hard
  sort key ahead of the round-robin cursor — so among equal tier/priority
  servers, the fastest-measured one was ALWAYS picked first and the
  round-robin never spread. Field symptom: three identical gpt-oss boxes
  where one took ~128 requests while the others sat idle (~19 and ~1),
  against a 7-slot pool that never filled (~0.13 req/s). That is the
  opposite of the guard's intent. Now round-robin still spreads the load,
  and a server is only *deprioritized* when it is a genuine wedge — its
  measured average is both >= 3x the group's best AND >= 30 s. A modest
  spread (106 s vs 157 s, same gpt-oss class) no longer overrides
  rotation, so every server's slots get used. Verified live: gpt-oss-a/b/c
  went from 19/128/111 lifetime requests (a starved) to an even 14/10/11
  after restart, and a 1000x wedge (0.2 s vs 200 s) is still avoided.
- **Every usable endpoint gets used up to the concurrency level.** qwen
  (a healthy 1-slot llama endpoint) had `priority: 1` vs gpt-oss's 2, so
  it was a silent last-resort fallback — it sat at ~1 lifetime request
  while gpt-oss took everything. Raised qwen to `priority: 2` (first-class
  participant, same tier). Now with N concurrent generations the pool
  spreads across all N available endpoints: verified live the 4 endpoints
  went 5/6/7/2 (qwen getting its share when free, gpt-oss absorbing the
  overflow when qwen's single slot is busy).

## [KAISEN 0.1.8-alpha (candidate fallback + raw integrity)] — 2026-09-09

Never lose a generation; never guess the delimiters.

### Added

- **Candidate fallback — try the latest block, then the previous.** A
  reasoning model often writes a working program in an earlier ```` ``` ````
  block while the final one is truncated/broken. When a generation's build
  fails AND the deterministic autofix is exhausted, the engine now falls
  back to the previous candidate block and re-runs the pipeline — up to
  `autofix.max_candidates` (default **3**). Configure via config.json
  `autofix.max_candidates` or KAI `AUTOFIX candidates <n>`. `1` = old
  single-block extraction. `extract_code_candidates` returns the ordered
  best-first list (latest block first, duplicates/trivial fragments
  dropped).
- **llm_raw.txt NEVER loses output.** It now stores the full streamed
  reply (`reasoning_content`/``...`` included), not the
  `strip_reasoning`'d extract. Before, a thinking model that never closed
  its reasoning block yielded an empty raw file and the whole reasoning
  trace was gone — a lost generation AND paid-for tokens. Now:
  - `_save_raw` persists every streamed token, uncapped (falls back to the
    return only if nothing streamed);
  - OpenAI-compatible streaming captures `delta.reasoning_content` natively
    (the API tells us the delimiter — no guessing);
  - llama.cpp `reasoning_format` is learned from a FREE `/props` call, so
    we strip reasoning only when the server inlines it in content, not when
    it already separates it.
- **`extract_code` returns the LAST working block for every language** (not
  the largest reasoning snippet), and a working program inside reasoning is
  picked when the final block is absent/truncated. Regression tests in
  `tests/test_extract_code.py`.

### Fixed

- **`BUDGET` alias collision** — `"budget"` was an alias of both `BUDGET`
  and `ESTIMATE`, so `BUDGET` silently ran `ESTIMATE`; the alias index is now
  first-wins.
- `llm_raw.txt` was empty for error generations in some cases (the raw was
  written from the stripped return, or not written on request failure).

## [KAISEN 0.1.8-alpha (generation log)] — 2026-09-09

The full per-generation log is readable on demand.

### Added

- **KAI `GEN <n> [ON <pid>] [RAW|CODE|PROMPT|DIFF]`** — the complete record
  of a single generation: the prompt sent to the LLM, its RAW reply
  (reasoning included, un-truncated — the LIVE GENERATIONS window scrolls
  away too fast to read a long thinking trace), the extracted program, the
  diff vs the champion/baseline, and any repair feedback. One field arg
  (`GEN 246 CODE`) returns just that part. Backed by
  `GET /api/projects/{pid}/gen/{n}`.
- **MANUAL §5 "Where a generation goes"** — documents `runs/gen_NNNNNN/`
  (`prompt.txt`, `llm_raw.txt`, `candidate.<ext>`, `diff.json`, `program`,
  `repair.txt`) and the `GEN` command.

## [KAISEN 0.1.8-alpha (any-model extraction)] — 2026-09-09

The code extractor now returns the FINAL answer for every language, not the
largest fenced snippet.

### Fixed

- **`extract_code` picks the last real code block, language-agnostic.** The
  old logic returned `max(..., key=len)` — the LARGEST fenced block. But
  reasoning models (Qwen, DeepSeek, gpt-oss) write many ```` ``` ````
  scratch snippets while thinking, then the actual program LAST; when a
  scratch snippet happened to be longer, it won and the real program was
  discarded. Now the LAST block that contains real code wins by position
  ("largest AND last working codeblock", matching the original hand-made
  KAISEN), with a fallback to the largest only when the trailing block is a
  genuinely trivial fragment (an aborted turn). Works for all 23 languages
  via their starter patterns (`#include`/`int main`/`fn main`/`def`/…).
  Regression tests in `tests/test_extract_code.py`. Verified live: a
  DeepSeek reply (```python fenced, thinking about it, then the program)
  extracts exactly `for i in range(1, 6): print(i)` with no reasoning leak.
- **`BUDGET` command truly routes to BUDGET.** `"budget"` was an alias of
  both `BUDGET` and `ESTIMATE`; the dict-order collision made `BUDGET`
  silently run `ESTIMATE`. The alias index is now first-wins so a real
  command name is never shadowed by a synonym. `BUDGET SERVER <sid>` status
  and `…SET max_tokens N reset R` now work.

## [KAISEN 0.1.8-alpha (budget + polish)] — 2026-09-09

Per-model usage budgets + a sticky topbar.

### Added

- **Per-server usage budget.** `llm.servers[].budget` = `{max_tokens,
  max_generations, reset}` (optional). Caps how many tokens / generations a
  model may consume inside a reset window; an exhausted server drops out of
  routing until the window rolls over — the "1M free tokens every 3 hours"
  safety valve for frontier models. Values parse forgivingly: tokens
  `1000000` / `1M` / `1,000,000` / `2.5M` / `500K`; reset `30s` / `5m` /
  `12h` / `3d` / `1w` / `12:00:00` (= 12 h). Counts are real (streaming
  included); reset is a rolling window. Configure via GUI → Settings → LLM
  Servers → **budget**, KAI `BUDGET SERVER <sid> SET max_tokens 1M reset
  3h`, or `GET/POST /api/servers/budget/{sid}`. (`kaisen/budget.py`, wired
  into `Server.record`/`acquire` so routing skips exhausted servers.)
- **Sticky topbar.** The `.topbar` (brand + nav + status pill) now stays
  pinned while scrolling — before, the bar scrolled away while the logo and
  status pill stayed fixed, leaving them floating alone over content.
  Brand/status are anchored to the sticky bar (absolute, not fixed); the
  expanded status dropdown stays fixed so it floats above everything.
- **KAI `MODELCHECK [<sid>]`** — verify a server's STREAMING path (what a
  generation + the GUI live view use): first-token latency, whether content
  reaches the stream, prefill tps. Catches "generates in the model log but
  the KAISEN chat stays empty" (`POST /api/servers/modelcheck/{sid}`).
- **`LOGS [pid] [lines <n>] [grep <text>]`** KAI command + `GET
  /api/engine/logs` — engine log lines with filters.

### Fixed

- **Live-session prefill visibility.** A session that has started but not
  yet received a token reports `prefill: true` (with elapsed wait), so the
  live view shows "prefilling" instead of an empty box during a slow
  single-slot prefill.
- **Concurrency capped at real slot count.** Config `max_concurrent` can
  over-subscribe a single-slot server (queuing N generations invisibly
  behind one slot); the effective capacity is now capped at the detected
  `/slots` count, learned at health/probe time.
- **Thinking-model streaming regression test** — the engine's streaming path
  returns clean code (reasoning stripped) for Qwen3/DeepSeek-R1 `…`
  replies.

## [KAISEN 0.1.8-alpha (multi-model)] — 2026-09-09

Every instruct model works on a raw `/completion` server — not just gpt-oss.

### Added

- **Native framing for every instruct model.** KAISEN now opens each raw
  `/completion` prompt in THAT server's resolved `chat_template` (gptoss,
  qwen/chatml, llama3, gemma, mistral, deepseek, …) — previously only
  gpt-oss got native framing. A bare prompt degrades instruct models:
  gpt-oss emits erratic continuations, Qwen3 emits **nothing** (2
  whitespace tokens on a raw code-gen prompt — verified live). Roll-your-own
  multi-turn loops (deepwork, project agent) pass `templated=True` so their
  own continuation format is preserved; `chat_template: "none"` keeps
  historical raw behavior.
- **Qwen3/DeepSeek-R1 think-block stripped.** `strip_reasoning` now also
  drops the `<think>...</think>` reasoning block (not just gpt-oss's
  `<|channel|>final` marker). An unclosed `<think>` (budget exhausted
  mid-thought) yields nothing usable → `""`. Qwen3 via KAISEN now returns
  clean code with no reasoning in the captured reply (verified live).
- **KAI `LOGS` command** — `LOGS [pid] [lines <n>] [grep <text>]` returns
  recent engine log lines, backed by `GET /api/engine/logs` (reads the
  engine's in-memory `_last_log` deque, filters by lines/grep). HELP +
  aliases (`LOG`/`TAIL`).

### Changed

- `docs/MODELS.md` / README: the "other models keep raw prompts" claim is
  gone — every instruct model is framed natively; `chat_template: "none"`
  opts out.

## [KAISEN 0.1.8-alpha (follow-up)] — 2026-09-09

Second-pass fixes from the review of the gpt-oss work.

### Fixed

- **Add-server modal no longer pre-fills `{"temperature": 0.7}`** — the
  Params field is now blank by default (blank = server/model defaults),
  with an example in the placeholder. This was the actual source of the
  "base temperature 0.7" impression from the user discussion.
- **Trailing `<|end|>` token dropped from captured gpt-oss replies.**
  The model closes its turn with `<|end|>` after the final answer; left in
  place, marker-scanning consumers (DeepworkAgent's CoT cut) truncated a
  clean reply to nothing. `strip_reasoning` now removes it — captured
  answers contain no `<token>` markup at all (verified live).

### Changed

- `docs/MODELS.md`: GPT-OSS row now documents hybrid reasoning, native
  framing, channel stripping, and the `reasoning_effort` knob; the `auto`
  bullet reflects init-time resolution.
- README KAI notes: gpt-oss thinks on KAI turns too — set
  `reasoning_effort: "low"` for snappy command turns.

## [KAISEN 0.1.8-alpha] — 2026-09-09

gpt-oss reasons where it should, and the inference knobs are yours.

### Added

- **Native gpt-oss framing + reasoning-channel stripping.** Raw prompts
  sent to a llama.cpp `/completion` endpoint are now opened in gpt-oss's
  native channel format (`chat_template: auto` → `gptoss`; other models
  and explicit `"none"` keep the historical raw behavior — verified
  against a live b10402 box that gpt-oss degrades on bare prompts). The
  model's analysis channel is stripped from the captured answer (everything
  up to the last `<|channel|>final<|message|>` marker), so thinking never
  pollutes extracted code; live token streaming still shows the reasoning.
  `params.reasoning_effort` (`low`/`medium`/`high`) passes straight through
  per request — document the quality trade-offs in MANUAL §13 "Tuning
  inference quality".
- **First-run wizard: optional inference params.** The onboarding model
  form no longer bakes `{"temperature": 0.6}` into every new server; a new
  *Inference params (JSON)* field may stay blank, which means "the
  server/model's own defaults" (gpt-oss: temperature 0.65 per its model
  file). The Add-server modal already accepted free-form JSON.
- **Pipeline flowchart** (mermaid) in MANUAL §6 — prompt → routing →
  extraction → guardrails → build/verify/score → autofix ladder → LLM
  repair → scoring → champion, with every failure exit labelled.
- **MANUAL §13 "Tuning inference quality"** — temperature semantics (blank
  = server default), reasoning_effort guidance, and the n_predict budget
  note for thinking tokens.

### Fixed

- README autofix ladder now lists all five stages (per-compiler nudges
  were missing) and states LLM repair correctly: up to `llm_repair_max`
  (default 3) passes per generation, **on by default** — a failed build
  gets the candidate source plus the compiler error fed back to the model
  unless `autofix.llm_repair: false`. MANUAL §7 carries the same note.
- `kaisen/__init__.py` version drift (0.1.5 → 0.1.8, matching the
  changelog).

## [KAISEN 0.1.6-alpha] — 2026-09-06

The factory speaks every language in the registry, and every project's
timeouts are measured, not guessed.

### Added

- **Factory covers all 23 registry languages.** Baselines now exist for
  C, C++, CUDA, Python, Java, JavaScript, TypeScript, C#, Go, Rust,
  Kotlin, Swift, PHP, Ruby, R, Zig, Scala, Dart, Haskell, Lua, Perl,
  Shell and D. C++/CUDA derive from the C baselines through a verified
  transform layer (void* casts for the C++ frontend — any transform bug
  fails the self-check sweep and never ships); JavaScript, Perl and
  Shell are hand-written and proven by the same gate on this machine;
  the remaining languages are hand-written against the C reference.
  Build scripts for all 23 probe the registry's toolchain candidates in
  order (compiled: first compiler found wins; interpreted: shebang is
  insured with the first interpreter found; JVM/.NET/TS/Zig emit a small
  wrapper so the artifact contract — runs directly with argv — holds
  uniformly). `create_all` now PREFLIGHTS each language: missing
  toolchain ⇒ skip row reported as `NO TOOLCHAIN (skipped): …`, never a
  broken registration. A machine that has the toolchain provisions and
  proves those languages itself.
- **Empirical per-language timeouts, user-overridable.** Every baseline
  is built and run on its full workload before registration (the
  self-check IS the trial run — `check_project` now respects each
  project's own step timeouts instead of a blanket 1200 s). Measured
  worst cases feed `factory.LANG_BUILD_TIMEOUT` / `LANG_CASE_TIMEOUT`;
  policy caps: **2 min max compile, 10 min max execution** per project.
  Dictate the expected times via KAI (`FACTORY … BUILD_TIMEOUT <s>
  CASE_TIMEOUT <s>`) or GUI → Settings → *Factory timeouts*
  (`config.json` `factory.build_timeout` / `factory.case_timeout`,
  null = per-language empirical default). Slow-interpreted projects get
  scaled workloads/domains from the same measurements (shell: C-scale
  workloads measured at 478 s total → scaled to ~80 s; fuzz domains for
  prime-count/fib-mod/sum-range capped so a full 200-case gate stays
  inside the verify timeout).

### Fixed

- Workload registry: explicit workloads named only c/rust/go/python —
  every other language now inherits the C scale, so `make_project` can
  no longer KeyError on a new language.


## [KAISEN 0.1.7-alpha] — 2026-09-06

Auto-fix speaks every compiler's language, no LLM turn needed.

### Added

- **Per-compiler nudge backends (no LLM turn).** `kaisen/autofix/` is
  now a package with one module per language, each parsing THAT
  compiler's own diagnostics and doing exactly what it suggests — the
  same idea as the gcc fixer (parse "did you forget to include…?" /
  "did you mean…?"), but for every toolchain:
  - **rustc** — `expected \`;\` … add \`;\` here` (append `;`),
    `unclosed delimiter` (close the block), `cannot find module or
    crate \`fmt\`` → `use std::fmt;`.
  - **go** — `unexpected EOF, expected }` (close the block),
    `undefined: fmt` → `import "fmt"` (only known stdlib packages).
  - **bash/sh** — `unexpected EOF while looking for matching \`)\``
    (close the paren), `unexpected token \`fi\`` / `\`done\`` (insert
    the missing `then` / `do`).
  - **node (JavaScript/TypeScript)** — `Unexpected end of input`
    (close the block).
  - **python (ast)** — `expected ':'` (append it), `expected an
    indented block` (insert `pass`).
  - **perl** — `syntax error` with an unbalanced delimiter (close it).
  Every fix is error-driven: one fix per turn, rebuilt after each,
  never re-applied, and reverted if it breaks a build that previously
  succeeded (`autofix_nudge`, `kaisen/autofix/engine.py`). The default
  `resolve_mode` now maps every language with a backend to `"nudge"`;
  the C family keeps the gcc fixer and Python keeps the linter fixer.
- **One-change diff guard (P1.13).** `data.max_changed_lines: N` counts
  how many lines a candidate touches vs the champion and rejects any that
  exceed N (outcome `diff_violation`) before the pipeline — a guardrail,
  not a prompt, so "change ONE value" is enforceable. Line-level
  (`difflib`); absent/0 = off.
- **The factory self-check found and we fixed three real baseline bugs**
  (in `kaisen/factory.py`): `reverse-str-perl` (unparenthesized
  `reverse` swallowed the newline argument), `levenshtein-perl` (lexical
  `$a`/`$b` shadowed sort's special vars → broken min), and
  `caesar-shift-shell` (the non-POSIX `%c` form quoted the numeric
  string; now octal escapes). All three now pass the gate.

### Fixed

- `kaisen/autofix` restructured from a single `autofix.py` module into a
  package (`c_family.py` + one module per language); the public API
  (`autofix_build`, `parse_hints`, `resolve_mode`, `apply_fix`, …) is
  re-exported unchanged, so the pipeline and existing tests were
  updated only where the behavior intentionally changed (non-C/Python
  languages that had no fixer now get one).


## [KAISEN 0.1.8-alpha] — 2026-09-06

Every factory baseline is now proven on a real toolchain, and toolchain
availability is visible per OS.

### Added

- **All 23 registry languages now have verified baselines.** The factory
  test (`test_registry_is_complete`) enforces a baseline + workload for
  every (algorithm, language) pair. The ten languages that previously
  relied on "the self-check gate on a capable machine" now have
  hand-written, toolchain-verified baselines in `kaisen/factory_langs.py`
  (Java, TypeScript, C#, Kotlin, Swift, Zig, Scala, Dart, Haskell, D —
  25 algorithms each). Every baseline was compiled and run against the
  trusted Python reference on this machine; `tools/verify_factory_baselines.py`
  is the reusable per-(algo,lang) gate for any baseline module.
- **OS-aware toolchain status.** `kaisen/languages.py` learns the running
  OS family and reports, per language, whether the compiler/interpreter is
  present (PATH + the OS's standard install dirs), which binary, and the
  exact install command for that platform (apt/snap on Linux, brew on
  macOS, winget on Windows). Surfaced everywhere:
  - KAI `TOOLCHAINS` — a per-language table of OK / MISSING + install hint;
  - GUI → Settings → **Toolchains** tab (`GET /api/toolchains`);
  - `toolchain_status`/`toolchain_status_all`/`install_hint` in Python.
- **Per-compiler build contracts fixed** (found by verifying the new
  baselines): the Java build script's `javap` now uses the class basename
  (the absolute path broke entry-point discovery), and Kotlin uses `-d`
  (not `-o`) for the output jar.

### Fixed

- Interpreted-language check now reports status for python/javascript/php/
  ruby/r/lua/perl/shell interpreters too (compiled used to be the only
  probed kind).


## [KAISEN 0.1.5-alpha] — 2026-09-06

Campaign release: the "fast but wrong" hole is closed with a differential
fuzz gate, and long multi-project campaigns get first-class tooling —
factory, driver, bug capture, triage.

The campaign driver adopts newly registered projects live (no restart),
  and `FACTORY ... FORCE` re-provisions existing projects so factory fixes
  reach already-registered specs.

### Added

- **Fuzz gate — correctness on seeded cases, not just fixed tests.** A
  verify step that checks five hard-coded inputs can be fooled by a
  candidate that is right on the test slice and wrong everywhere else.
  New `kaisen/fuzzlib.py` generates SEEDED case sets per problem family
  (`int`, `pair_int`, `str`): boundary values (0/1, powers of two ±1,
  domain edges, empty string) plus seeded randoms — same seed gives
  identical cases forever, so a failing case is reproducible exactly.
  Projects carry `fuzz_cases.json` (inputs + reference outputs computed
  from a trusted reference at creation time); the shared verify step
  `harness/fuzz_verify.py` replays every case against the candidate and
  fails on the first mismatch with a machine-readable diagnostic
  (`FUZZ MISMATCH case=42 tag=rand:7 input=[...] expected='...' got='...'`,
  plus `FUZZ CRASH` / `FUZZ TIMEOUT`). Compare modes: `exact` (default),
  `sorted_lines`, `float_last` (relative tolerance 1e-6, understands
  `key=value` metric tokens).
- **Project factory — algorithm × language campaigns in one command.**
  `kaisen/factory.py` + KAI `FACTORY [ALGOS a,b] [LANGS c,python,rust,go]
  [CASES n]`: 25 algorithm families × 4 languages = 100 projects. The
  original ten (prime counting, popcount, GCD, Fibonacci mod, divisor
  count, Collatz stopping time, range sum, string reverse, palindrome
  check, run-length encoding) are joined by fifteen from integer math
  (primality, integer sqrt, digital root, trailing zero bits, total prime
  factors, nth prime, happy-number steps, modular exponentiation), strings
  (Levenshtein distance, LCS length, longest palindromic substring, KMP
  prefix function, Caesar shift) and lists (maximum subarray sum, count
  inversions). Every project ships a naive baseline, its own
  build/fuzz/score harness and a seeded fuzz gate; three new input
  families (`pair_str`, `triple_int`, `intlist`) feed the string-pair,
  triple-argument and list problems. Before registration the factory
  PROVES each project works: baseline must build, pass its full fuzz gate
  against the reference, and score — broken combinations are reported,
  never shipped. `FACTORY ... FORCE` re-provisions projects that are
  already registered (delete + recreate), so a factory fix — new contract
  text, repaired baseline — reaches the live pool without manual surgery.
  Per-language fuzz-domain overrides let slow-baseline languages scale
  their domain down (prime-count-python: n=10^6 costs ~30-90s per naive
  case; its projects now fuzz to n=2×10^4, self-check dropped 244s → 7s).
- **Campaign driver — resumable multi-project runs.** `kaisen/campaign.py`
  (CLI: `python3 -m kaisen.campaign [TARGET n] [PARALLEL k] [POLL s] |
  STATUS | STOP`) runs every pool project to N generations each, filling
  at most K engine slots at a time. State lives in `campaign.json` with a
  per-project history anchor: crash or restart mid-campaign and it resumes
  exactly where it left off (engines persist via `engine_pool.json`;
  progress before the crash counts, nothing double-counts). Semantics
  match `RUN <n>`: only SCORED generations (fitness measured) count
  toward the target — failed attempts never burn budget. The driver also
  adopts projects registered in the pool mid-campaign (live `FACTORY`
  scale-ups need no restart), and if a project's history shrinks below its
  anchor (re-provisioning wiped its runs) it re-anchors at the new start
  instead of replaying ghost generations.
- **Bug capture + triage.** Every stage failure of a running campaign
  project is appended to `campaign_bugs.jsonl` (exactly once per
  generation — anchored, restart-safe). `python3 -m kaisen.triage` groups
  rows by (project, outcome, signature), separates expected candidate
  noise (a generation's code wrong on one fuzz input) from HARNESS
  SUSPECTS (same stage failing the same way ≥3 generations in a row —
  toolchain/spec problems the LLM cannot fix), and prints a reproduction
  pointer (`runs/gen_NNNN/` + the exact failing input) for every group.
- **C builds now reject implicit function declarations**: the C build
  script compiles with `-Werror=implicit-function-declaration`. This
  class of bug was silent before: a missing `#include <stdlib.h>` makes
  gcc assume `atol`/`strtoul` return `int`, truncating 64-bit results —
  the digital-root baseline returned garbage for n = 10^15 while passing
  every small case. All fourteen affected baselines now include
  `<stdlib.h>`, and the build fails fast with a clear message instead of
  shipping a binary that lies about half its inputs.

### Fixed

- **FACTORY shipped empty harnesses (silent)**: the registration payload
  put bundled `files` at the top level of the POST body, but the server
  reads them from `spec["files"]` — so 40 projects registered with zero
  files on disk and every build failed with "No such file or directory".
  The triage tool caught it on the first live campaign run (harness-
  suspect heuristic); payload now nests files in the spec, surfaces
  server warnings, and a regression test pins the shape.
- **Campaign budget burned on failures (silent)**: driver progress counted
  every iteration-history entry, but failed generations land there too —
  four projects failing every generation hit "50/50" in ten minutes and
  were marked done with zero champions. Progress now counts SCORED
  generations only (fitness measured), matching `RUN <n>` semantics; a
  regression test pins it (an all-failing project must keep running).
- **Factory prompts never said where the input comes from**: the contract
  text described the task but not the I/O protocol, so candidates
  defaulted to stdin while the fuzz gate passes argv — whole projects
  failed every generation with empty output and an empty champion block
  to learn from. Every factory project now carries an explicit
  `I/O PROTOCOL` (argv[1..], per-language pointers, "NEVER read from
  stdin") plus a concrete example computed from the reference, in
  `data.contract_text`; the collatz goal text also dropped a misleading
  "memoization is the main win" hint.
- **Triage re-flagged fixed bugs forever**: the harness-suspect heuristic
  ran over all history, so an already-fixed failure kept shouting in
  every report. Suspects are now freshness-gated (last row ≤15 min) and
  every group shows "last seen Nm ago".


## [0.1.4-alpha] — 2026-09-06

LLM-layer resilience release: a slow or crashing llama.cpp box no longer
silently eats generations, and the GUI config save no longer corrupts
`config.json`.

### Fixed

- **GUI config save wiped fields the panel doesn't show**: `PUT /api/config`
  replaced whole sections, so every "Save" from Settings dropped
  `llm.retry_backoff`, `llm.routing`, `llm.allowlists` and — worst —
  `server.api_key` (the dashboard password silently stopped working after
  the next save). Sections now deep-merge: nested dicts merge key-by-key,
  scalars and lists replace.
- **Generations discarded while the server was still working** (field
  report: "generations don't get counted most of the time"): client-side
  deadline *guesses* — a before-first-token timeout scaled from prompt
  size and measured prefill speed, plus a total stream budget — killed
  slow-but-alive generations on slow or loaded boxes; the model was still
  chewing the prompt when its own output got thrown away. The policy is
  now simple and honest: **by default there is NO before-first-token
  limit** — KAISEN waits as long as prefill needs and accepts the output
  whenever it arrives; a stream that keeps producing tokens is never cut
  off by a total time budget. The only remaining time policy is
  `nodata_timeout` BETWEEN tokens, so a genuinely stalled decode still
  fails fast. Opt-in protection: new `llm.first_token_timeout` (default
  0 = no limit) hard-fails when no token arrives within N seconds — for
  llama.cpp the error says whether `/slots` showed visible work. Exposed
  in Settings as "First-token timeout".
- **Server death mid-stream misclassified**: a llama.cpp crash while
  streaming (OOM is common with several instances on one GPU) surfaced as
  a generic failure. The error now carries kind `stream`, the endpoint is
  marked offline + banned, and the request retries elsewhere.
- **401/403 marked the server offline**: an auth error means the server
  ANSWERED — marking it offline hid the real problem (wrong key) behind a
  "server down" state. Kind `auth` now keeps the server online with a
  longer ban; the operator sees the key problem, not a phantom outage.
- **Every engine re-hammered dead servers**: reachability was tracked per
  orchestrator instance. Health is now one shared record per endpoint for
  the whole process — every engine/pipeline sees one truth and only the
  re-probe loop touches an offline server.
- **Pool concentration: N identical boxes, only box #1 ever called**: the
  cost-first sort keyed on (tier, priority, inflight) — for identical
  servers with sequential calls that's always (equal, equal, 0), so a
  stable sort returned the first server in config order forever. A shared
  round-robin cursor now rotates among equals (tier and priority still
  win outright; load breaks remaining ties). Field-verified: three boxes
  went from 100%/0%/0% to an even split.

### Added

- **Error-kind classification** (`connection` / `stream` / `auth` /
  `http` / `timeout` / `cancelled`) driving the orchestrator reaction:
  `connection`/`stream` → offline + ban; `auth` → online, longer ban;
  `timeout`/`http` → ban only, never offline. Cancellation is its own kind
  and never penalizes the server.
- **Background re-probe of offline servers**: every offline-but-active
  server is re-probed every `llm.reprobe_interval` seconds (default 30;
  `GET /health` for llama.cpp, `GET /models` for OpenAI-type). Restart the
  crashed instance and it rejoins the pool on its own — no GUI toggle —
  with a `[KAISEN] LLM server … back online` log line. `0` disables.
- **`llm.nodata_timeout`** (default 120 s): max silence BETWEEN tokens —
  a stalled decode fails after this long. Exposed in Settings as
  "No-data timeout".
- **Prefill visibility**: per-server `last_ttft` (time to first token) and
  `prefill_tps` in the LLM server panel — "how long does filling take on
  this box" is visible instead of guessed.
- **Resilience regression suite** (`tests/test_llm_resilience.py`, 13
  tests): no-limit-by-default and flat opt-in cap, long-prefill survival
  with unhelpful `/slots` telemetry, hard-cap failure kind, streaming
  completion while tokens flow, mid-stream drop kind, error-kind
  classification, shared health across orchestrators, re-probe recovery
  + loop idempotency, cancel-during-silence latency, and the config
  deep-merge contract.
- **`install.sh`**: one-command setup (venv + deps) that works on PEP-668
  "externally managed" Pythons (Ubuntu 24.04/26.04, Debian 12+, Fedora).

Field-verified against three live llama.cpp instances (one healthy, two
crashed): SMOKE passed, 13 generations evolved a C prime-counter from
134.7 ms to 1.3 ms (100×) while routing worked around both dead servers;
their offline state was recorded without error spam and the re-probe loop
kept watching for their return.

## [0.1.3-alpha] — 2026-09-04

Windows compatibility release + field-crash fixes from user reports.

### Fixed

- **Suggest crash on gate failure** (`UnboundLocalError: notes`): when a
  validation gate failed BEFORE the smoke run, the repair section read
  `stage`/`notes`/`reason`, which only exist after a smoke run — the whole
  suggest flow died (hit in the wild with gpt-oss replies carrying
  `<|channel|>` reasoning tokens that trip JSON extraction). The variables
  now default before the branch; gate errors become the repair feedback.
- **charmap codec crash on non-ASCII model output**: lint/autofix wrote
  candidate code to temp files without an explicit encoding — under a
  non-UTF-8 locale (cp1252 "charmap" on Windows) characters like U+202F
  (narrow no-break space, which gpt-oss emits) raised
  `UnicodeEncodeError` ("Suggest failed: 'charmap' codec can't encode
  character '\u202f'"). All temp-file writes are now explicit UTF-8 and all
  toolchain output decodes as UTF-8 with replacement.
- **400 spam in the dashboard console**: with no engine running,
  `/api/active`, `/api/state` and `/api/workers` (polled every 2 s) — plus
  `/api/llm/live`, `/api/model/status`, `/api/debug/logs` — returned 400.
  No-engine is a NORMAL state: all read endpoints now answer 200 with
  `no_engine: true` / empty payloads, and the frontend treats it as the
  welcome state instead of an error.
- **Demo build crash when no C compiler is installed** (field report: box
  without gcc — every generation `build_fail` with a raw
  `FileNotFoundError` traceback instead of a readable error): the demo
  harness now resolves the compiler as `gcc → cc → clang`, and a missing
  toolchain exits with an OS-specific install hint (Miniconda/MSYS2 on
  Windows) instead of an unhandled traceback.
- **Toolchain preflight at engine start**: a compiled-language project no
  longer starts when its toolchain is absent from PATH — the engine stays
  stopped and surfaces the actionable error (dashboard fleet row + modal
  on play/resume) instead of burning generations of build_fail.
- **Garbled generation-list rows when details contain quotes** (every
  Python traceback does: `File "…"`): `escapeHtml` now escapes quotes too,
  so `title="…"` attributes can no longer break out of the markup.
- **Windows artifact naming**: MinGW gcc appends `.exe` to extensionless
  `-o` targets; on Windows the `{artifact}` token for compiled projects
  now carries the suffix so build, verify and score agree on one file.

### Added

- **Windows process supervision**: `run_subprocess` no longer drains pipes
  with `select()` (POSIX-only — on Windows it deadlocks as soon as a child
  fills the 64 KiB pipe buffer); each pipe now has its own reader thread on
  every OS. Live-telemetry (`KAISEN_PROGRESS`) parsing is unchanged.
- **Cross-platform tree kill**: timeouts, aborts and worker kills now take
  down the whole harness + candidate tree (`taskkill /T` with psutil
  fallback on Windows, process-group SIGKILL elsewhere).
- **Windows path recognition in guardrails**: drive paths (`C:\…`) are
  recognized as absolute on every OS (in-project trusted, out-of-project
  denied — never falling through to the bare-launcher allowlist), and
  relative programs with separators resolve against the PROJECT dir at scan
  time, matching execution-time resolution.
- `.py` step programs run through the active interpreter on non-POSIX hosts;
  the custom-fixer invocation uses `sys.executable` (not hardcoded
  `python3`); the file-open endpoint falls back to `os.startfile`.
- Regression tests: `tests/test_windows_compat.py` — no-deadlock drain of
  >64 KiB output, tree kill on timeout, guardrail path policy (POSIX +
  Windows drive paths), the suggest gate-failure path, and U+202F linting
  under a forced ASCII locale.

### Changed

- Frontend `loadActive`/`fetchState` handle the clean no-engine response
  (welcome picker + config-based server registry pre-launch).

## [0.1.2-alpha] — 2026-08-19

Second field-test release: the operator loop made first-class, budget and
staleness correctness, and opt-in diversity — all from real campaign pain.

### Added

- **`SCORE <path> [ON <pid>]`** (KAI + `POST /api/projects/{pid}/score`):
  score any file through the project's full build+verify+score pipeline with
  no engine and no run — the operator writes a candidate, the harness scores
  it, the result lands as an audit copy + `result.json` under `runs/score_*`.
- **`FUZZY <n> [ON <pid>]`** (KAI + `POST /api/engine/fuzzy`): opt-in prompt
  diversity — each generation is seeded with a random one of the top N scored
  iterations instead of the champion, and the prompt also carries the mule's
  own last 10 scored outcomes with delta vs champion.  Default off; runtime
  only (resets on restart).
- **`BUDGET`** KAI command: in-flight run's budget at a glance (scored so far
  vs target + time remaining).
- **`RUN ALL [FOR <secs>] [WITH <k>]`**: start every pool member at once —
  same budget and pipeline count each, multi-engine orchestration as opt-in
  only (single-project `RUN` unchanged).
- **Pool utilization line**: `STATUS` now shows `LLM PIPELINES x/y (z in
  flight)` so a glance tells you how much of your active LLM capacity is
  actually in use (GUI unchanged — the server list already carries it).
- **Engine crash recovery**: the running pool is persisted to
  `engine_pool.json` (gitignored) on start/stop/multi changes; the next
  daemon boot restores it — a restart no longer silently kills in-flight
  runs.  Only real projects restore; temp/ is wiped at startup.
- **Two-stage scoring** (`stage: screen|confirm` on score steps): the
  confirm metric — not the noisy screen — is what selects the champion;
  early-abort never kills a confirm benchmark.  GUI-safe (spec field passes
  through untouched).
- **Smoke outcomes persisted** to `projects/<id>/smoke_results.json` (capped
  history) and the daemon log — a smoke that outlives the HTTP read timeout
  is still readable afterwards.
- **Per-generation diff summary**: `runs/gen_NNNN/diff.json` with line-level
  diff counts against `data.baseline_source` for every scored generation.
- **Valid-rate telemetry**: STATUS/API show rolling valid-rate and per-outcome
  counts — a toxic run is visible at a glance.
- **Baseline drift guard**: `data.baseline_source` hash recorded in state.json;
  a change since the last run is logged loudly (outcome
  `baseline_source_changed`) instead of scoring against a stale reference.
- **Retention policy**: opt-in `engine.retention {enabled, keep_last,
  keep_best}` prunes old `runs/gen_*` dirs (champion + in-flight always kept).
- **Autofix knobs declarative**: project spec `engine.autofix {tries, repair}`
  participates in the cap chain (KAI override > spec > config) and STATUS
  shows the active policy.
- **Opt-in build caching**: `engine.build_cache: true` routes the build
  step through a per-project ccache masquerade (`CCACHE_DIR` =
  `projects/<id>/.kaisen_cache`), reusing unchanged translation units across
  generations — roughly an order of magnitude fewer compile seconds per
  generation.  caches the compile (`-c`) phase (links are not cached by
  ccache — by design); the bundled demo harness now splits compile+link so it
  benefits out of the box.  Requires ccache on PATH; falls back to uncached
  builds with a warning.  Off by default (`cache: false` escape for
  non-deterministic toolchains).  Validated with a real ccache direct-hit
  test and a one-shot fallback test.

### Fixed

- **`RUN FOR <secs>` is a time budget only** — no longer also parses as
  "21600 generations".  `RUN <n>` = generations, `RUN FOR <secs>` = time,
  both = whichever comes first.  Paused time no longer burns the wall-clock
  budget (WAIT slides the deadline while the engine is paused).
- **Spec changes apply at the next generation**: engine and workers re-read
  `project.json` per generation, so step timeout bumps take effect without a
  restart; STATUS shows the active `spec_revision`.
- **Engine switch uses the temp registry** for temp projects (workers resolve
  the project's own root) — temp runs no longer leak into `projects/`.

### Changed

- `engine.autofix` and `engine.retention` are validated spec fields;
  `smoke_results.json` and `runs/score_*` audit dirs are gitignored.

## [0.1.1-alpha] — 2026-08-18

First field-test release.  Feedback from real runs (compressor-speedup task,
multi-model runs) drove a focused hardening pass without changing the core
evolution loop.

### Added

- **D language support** (`kaisen/languages.py`): D is now a first-class
  project language — `.d` extension, `d` fence tag, `dlang`/`d2` aliases,
  goal detection, D-specific danger patterns, and D toolchain launchers
  (`dmd`, `ldc2`, `gdc`, `rdmd`) in the guardrail allowlist.
- **Multi-model chat templates** (`kaisen/llm.py`): the LLM layer is no longer
  gpt-oss-only.  Raw `/completion` servers now render the model's native chat
  format via a per-server `chat_template` option (`auto | gptoss | chatml |
  qwen | llama3 | llama2 | gemma | mistral | deepseek | none`), auto-inferred
  from the model name.  OpenAI-compatible servers continue to use server-side
  templating.  See `docs/MODELS.md` for the compatibility matrix.
- **Edit-scope guard** (`kaisen/engine.py`, `kaisen/prompts_blocks/scope.md`):
  projects can declare `data.edit_scope: ["fname", ...]` so candidates that
  touch functions outside the allowed set are rejected before the pipeline.
- **Quiet benchmarking / CPU affinity** (`kaisen/config.py`, `kaisen/workers.py`):
  `workers.affinity` pins worker processes to cores and `workers.quiet` runs
  them at lower priority, so score timings stop swinging with load on shared
  boxes.
- **KAI sticky sessions** (`kaisen/kai.py`, `kaisen/server.py`): `PROJECT` now
  persists across HTTP requests via the `kaisen_kai_sid` cookie (curl `-c/-b`).
- **KAI `ON <pid>` parsing**: `STOP`, `SMOKE`, `PAUSE`, `RESUME` now accept
  `ON <pid>` to target another pool member without re-selecting it.
- **Run-goal persistence**: KAI run budgets survive a daemon restart
  (`kai_runs.json`, gitignored).
- **Hardened danger scan** (`kaisen/skills.py`): added exec-family calls
  (`execl`, `execve`, `posix_spawn`, `fexecve`, …), sockets, `dlopen`, `shm_open`,
  `ptrace`, and write-mode `fopen`/`open` detection to the candidate guardrail.

### Fixed

- **User program is sacred in project creation** (`kaisen/suggest.py`): when a
  user attaches a program, the suggested project always evolves that exact
  file — repair rounds may rewrite harness scripts but can no longer replace
  the user's program with an AI variant.
- **Temp-project visibility** (`kaisen/kai.py`, `kaisen/server.py`): `BEST`
  and the new `GET /api/projects/{pid}/best` endpoint now resolve projects
  under `temp/` too, and `POST /api/engine/switch` uses the temp registry so
  a temp project's engine actually runs against its own files.  KAI can now
  fish a temp run's champion while it evolves instead of only reading
  `projects/`.
- `lang_from_ext` now accepts full filenames/paths (not just bare extensions);
  `lang_from_goal` normalizes punctuation so "in D," matches.
- `data.baseline_source` defaults to the correct language extension for every
  language (previously D/Python-correct only for a hardcoded pair).

### Changed

- `config.example.json` documents the new `workers.affinity` / `workers.quiet`
  options and per-server `chat_template`.

### Notes for field testers

- The dangerous-call check remains a tripwire, not containment: process
  timeouts, RSS caps, and the worker isolation are the real fence.  A
  statically-undetectable trick (e.g. taking a function pointer to `socket`
  instead of calling it) can still slip past — treat untrusted model output
  accordingly.
- Scoring is only as honest as the harness: a loose verify gate will accept
  a fast-but-wrong program as a real speedup.  Gate on real output hashes.
