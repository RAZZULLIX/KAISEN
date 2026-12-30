# KAISEN — Complete Manual

This is the full reference for KAISEN, written for both humans and AI
agents. It covers every surface: the dashboard, projects, the pipeline,
the evolution engine, the KAI protocol, servers and routing, safety, and
configuration. For the KAI command-by-command reference see
[`docs/KAI.md`](docs/KAI.md).

---

## 1. What KAISEN is

KAISEN is a local-first framework that **evolves programs automatically**.
You describe a measurable goal ("make this kernel faster", "shrink this
file smaller"), give it a starting program, and it repeatedly:

1. asks an LLM for an improved candidate,
2. builds it,
3. verifies it,
4. scores it against the goal metrics,
5. keeps the champion, feeds it back as the next baseline.

Runs are endless by default, run several projects at once in the
background, and can be driven from the GUI, from the **KAI** text
protocol (designed for other AI agents), or from an AI agent inside the
GUI. Every generated artifact is validated by your own harness and by
hardcoded guardrails — KAISEN never trusts the model's word alone.

---

## 2. Core concepts

| Term | Meaning |
|---|---|
| **Project** | One evolution target: a spec (`project.json`) + harness programs + data. Lives in `projects/<id>/`. |
| **Spec** | The declarative project file: pipeline steps, metric schema, guardrails, prompts, skills. |
| **Harness** | YOUR programs (build/verify/score) that KAISEN runs to judge candidates. The harness is the ground truth. |
| **Candidate** | One LLM-generated version of the program (`runs/gen_XXXXXX/candidate.<ext>`). |
| **Generation** | One candidate + its full pipeline evaluation. |
| **Champion** | The best candidate so far (`best/program.<ext>`), used as the baseline for the next generation. |
| **Metric** | A number extracted from the score step's output (e.g. `time_ms`). Each metric has a direction (`lower`/`higher`) and a weight. |
| **Fitness** | The weighted composite of all metrics; the champion is the best fitness. |
| **Pipeline** | The per-candidate sequence: build → verify* → score*. |
| **Engine** | The background evolution loop for one project. Several engines run concurrently (the pool). |
| **Worker** | A process that executes pipelines; a SHARED pool of workers drains one FIFO job queue across ALL projects (never N projects × N worker sets). |

---

## 3. Quick start

```bash
pip install -r requirements.txt     # aiohttp, requests, psutil (+ pyflakes, ruff recommended)
python main.py                      # dashboard on http://127.0.0.1:8910
```

First run opens a setup wizard: connect an LLM server (local llama.cpp
`/completion` endpoint or any OpenAI-compatible API), then create a
project — one-click demo, AI-agent setup ("paste code + describe the
goal in words"), or manual (write the spec yourself).

Run without the GUI (headless evolution):

```bash
python main.py --project my-project --parallel-gens 2 --workers 4
```

Drive KAISEN from another AI agent via the KAI protocol:

```bash
python main.py --kai
```

---

## 4. The dashboard (GUI)

Four views:

### Dashboard
- **Status pill** — engine state, generation counter, best fitness, and
  "SYSTEM — N engines" when the pool is running.
- **ACTIVE ENGINES panel** — every engine in the pool: state dot, name,
  generation, best fitness, parallel generations, workers.
  Each row has **Select**, **Pause/Resume**, **Stop** — per project,
  without touching the others.
- **Worker cards** — per-worker live telemetry (the `live_fields` from
  the spec stream in real time).
- **System panel** — CPU/RAM/GPU metrics.

### Projects
- **Project cards** — create, open, delete; each shows its engine state
  and generation progress.
- **Pipeline canvas** — node-editor-style connected nodes. Each node is
  an inline **python or shell script** (or a harness file) with args,
  timeouts, and per-metric parse rules. Click to edit; arrows show the
  flow; **▶ Test pipeline** runs the real thing on the baseline in a
  temp copy.
- **Inject Custom Code** — queue a hand-written candidate as a
  generation (from the GUI or `CANDIDATE` in KAI).
- **Agent** — start a multi-turn AI agent over the project (see §13).

**SETS — project workspaces.**  A set is a named, loadable bundle of
projects for one research goal (e.g. "speed up 25 LLM-decoding
features").  Projects carry set TAGS (`tags: [...]` in the spec) and can
belong to several sets at once; untagged projects live in the default
view.  Entering a set scopes the dashboard to its projects and STOPS
everything outside it; **Start** launches the whole set's fleet at once,
**Exit** stops it again.  New projects created while a set is active
join it automatically.  Every step that could kill in-flight
generations asks for confirmation first.  Deleting a set only strips
its tag — projects are never deleted by it.  Definitions live in
`sets.json` (gitignored); the active workspace survives restarts and
the engine pool restores only inside it.  Design: `docs/SETS.md`.

 **HASHTAGS — sharing generations between same-code projects.**  Optional
`hashtags: ["fast-main"]` in a project spec (UI Project settings, KAI
`HASHTAGS`, API `PUT /api/projects/<id>/hashtags`). Projects with a common
hashtag AND the same code identity (baseline + build harness) share group-wide
generation numbers: semantic-equal code is one generation, valid and
constraint-violated candidates are evaluated once by each receiver under its own
prompt/constraints/metrics/goal, and build/verify/score failures are inherited
without re-running.  Joining triggers a one-time dedupe/backfill pass shown as
transient engine state `JOINING`; hashtag/prompt/constraint/goal edits apply
live.  Without hashtags nothing changes.  Design: `docs/SHARING.md`.

**EXPORT / IMPORT — `.kaisen.zip` bundles.**  One portable file for a
project OR a whole set.  By default the export is FULL: definition +
harness + prompts + baseline, plus the CURRENT BEST (everything `best/`
holds and its score/metrics/provenance) and the MEASURED baseline when the
engine has scored it.  `runs/` and `state.json` are machine-local and never
travel.  GUI: **Export** on every project row and **⬇ Export set** on the
set page open a small options modal first — uncheck "Include current best"
to ship project + baseline only, or "Include baseline" for the bare
pipeline definition; its measured score travels with it when available.
curl: `GET /api/projects/<id>/export` and `GET /api/sets/<sid>/export`
download the zip; `curl -T bundle.kaisen.zip http://host:port/api/import`
imports it (POST works too).  KAI: `EXPORT <id>` / `EXPORT SET <sid>
[to <path>]` and `IMPORT <path>`.  An import NEVER overwrites: colliding
ids are renamed `-2`, `-3`, … and every old → new mapping is reported;
a bundle with a guardrail-blocked pipeline is rejected whole, nothing
half-imported.  A set bundle carries its membership: imported members are
tagged with the (possibly renamed) set id; a plain project import lands
as an orphan in the default workspace.

### Notes
- Free-form notes with colors, archive, reorder, comments, and
  similarity checks (the LLM warns when you write something very
  similar to an existing note).

### Settings
- **LLM Servers** — add/remove servers with type, URL, tier, priority,
  context window, smartness, $/Mtoken cost, concurrency, params,
  payload template; health-probe buttons; active-server checkboxes.
- **Autofix (per project)** — on/off/custom fixer script (§7).
- **Snapshots** — list/restore project and config snapshots (§14).
- **Prefs / appearance** — UI preferences.

**The live window is POOL-WIDE.** Its chats come from every engine in the
pool (each chat names its project when more than one is streaming), exactly
like the pill — not just the selected project's.  A chat that waits states
why: `WAITING FOR A FREE LLM SLOT` (the pool is busy) or `NO USABLE LLM
SERVER — offline/banned; probing again automatically` (every endpoint is
down — the pool re-probes on demand instead of waiting out the periodic
cycle), so "nothing is streaming" never looks like a broken view.

---

## 5. Projects — anatomy and spec reference



```
projects/<id>/
  project.json   — the declarative spec
  harness/       — your build/verify/score programs
  prompts/       — optional modular prompt templates
  original.c     — the user's starting program (sacred baseline)
  data/          — protected test data (optional)
  runs/          — per-generation artifacts (runtime)
  best/          — champion artifacts (runtime)
  state.json     — engine state (runtime)
```

### Where a generation goes — the full per-generation log

Every generation's complete record lives in `runs/gen_NNNNNN/`:

| File | What it is |
|---|---|
| `prompt.txt` | the exact prompt sent to the LLM (goal + contract + champion code) |
| `llm_raw.txt` | the model's RAW reply — reasoning/thinking included, un-truncated |
| `candidate.<ext>` | the program actually extracted and pipelined (the final code) |
| `diff.json` | diff of the candidate vs the champion/baseline |
| `program` | the built artifact (after a successful build step) |
| `repair.txt` | the compiler-error feedback sent to the LLM repair layer, if any |

The **LIVE GENERATIONS** window streams these but scrolls/clears too fast to
read a long reasoning trace. For a history that stays put, use **KAI:**

```
GEN 246                  # the full log of generation 246 (session project)
GEN 246 CODE             # just the extracted program
GEN 246 RAW              # just the raw LLM reply (thinking included)
GEN 246 PROMPT           # just the prompt that was sent
GEN 246 DIFF             # just the diff vs the champion
GEN 246 ON fib-mod-rust  # explicit project
```

`GEN` reads the persistent archive (`runs/gen_NNNNNN/`), so it works for
any finished generation regardless of how many have streamed since. Same
data over HTTP: `GET /api/projects/<pid>/gen/<n>`.

### TEMP root — quick runs that leave no trace

For one-off agent runs ("make this kernel faster, read BEST, move on"),
create the project with the **TEMP** flag: `GOAL <words> TEMP` /
`CREATE <id> TEMP <json>` in KAI, or `{"temp": true}` in the
`POST /api/projects` body. The project then lives entirely under the
**`temp/` root** — never under `projects/` — and everything it writes
(runs, champion, state) is **wiped automatically when the server closes
AND at the next startup** (crash-safe). The real setup — projects/,
config.json, your harnesses — is never touched by temp activity, and a
temp project can never shadow a real one with the same id (real wins).
The GET `/api/projects` list marks temp projects with `"temp": true`.
projects/<id>/
  project.json   — the declarative spec
  harness/       — your build/verify/score programs
  prompts/       — optional modular prompt templates
  original.c     — the user's starting program (sacred baseline)
  data/          — protected test data (optional)
  runs/          — per-generation artifacts (runtime)
  best/          — champion artifacts (runtime)
  state.json     — engine state (runtime)
```

### `project.json` reference

| Field | Meaning |
|---|---|
| `id` | `[a-z0-9_-]+`, unique |
| `name` | display name |
| `description` | free text |
 | `tags` | set membership: `[set-id, ...]` — the project belongs to every set it is tagged with; `[]` = default view (§4, `docs/SETS.md`). Managed by the sets API, never by spec saves |
 | `hashtags` | opt-in generation-sharing group: `["fast-main", ...]` (leading `#` accepted, normalized lower-case). Same hashtag + same code identity shares candidates; each project scores them under its own goal/constraints (`docs/SHARING.md`, KAI `HASHTAGS`) |
 | `language` | any of the 23 languages (§19) |
| `artifact_name` | output file name of the build step |
| `steps.build` | one build command: `program`, `args`, `timeout`, `memory_limit_mb` |
| `steps.verify` | list of verify commands (same shape); all must pass |
| `steps.score` | list of score commands; must emit parseable metrics. A score step may declare `stage: "screen"|"confirm"` — the CONFIRM step's metric is what selects the champion (robust measurement); screen steps are cheap filters (§6) |
| `metrics` | `{key: {direction: lower\|higher, weight: float, unit?: str, constraint?: float}}` — at least one required. A `constraint` is a HARD gate: violating it rejects the candidate outright (outcome `constraint_violated`) — no fitness weighting can compensate. Enforce "without changing the output" here, not in a prompt |
| `goal` | the SUCCESS goal: `{when: {metric, op, value}, then: [...]}` — when the champion satisfies it, the project is STOPPED and reported, and it is not resumed on the next start (*Success goals* below) |
| `telemetry` | `{enabled, progress_token, live_fields}` — harness progress protocol (§6) |
| `engine` | `{workers, parallel_gens, max_parallel, reserve, autofix, retention, build_cache}` — startup sizing (project > config > 1/1). `parallel_gens`/`workers` here are the STARTUP defaults: a runtime change (KAI `RUN WITH k` / `WORKERS n`, the dashboard chips, `POST /api/engine/parallel_gens|workers`) is REMEMBERED across restarts for that project, and the API/GUI always report the running values. `parallel_gens` = the MAXIMUM number of LLM slots this project may hold at once (a concurrency cap, NOT a number of generation requests to pre-queue: there is NO generation queue — waiting pipelines hold no generation number/prompt/session; once a slot is granted, the prompt is built from the CURRENT champion and sent immediately); `max_parallel` = OPTIONAL extra ceiling (spend guard); `reserve` = OPTIONAL, hold this project's endpoints instead of sharing the pool (§9). `workers` is a MINIMUM for the SHARED pool (§8): the pool is process-wide, so N projects each asking 4 workers still yield 4 workers, not 4N; `autofix: {tries, repair}` sets per-project compile-loop caps (KAI override > spec > config); `retention: {enabled, keep_last, keep_best}` opt-in pruning of old `runs/gen_*` dirs (§8); `build_cache: true` routes the build through a per-project ccache masquerade (`CCACHE_DIR` = `projects/<id>/.kaisen_cache`) so unchanged translation units reuse across generations — off by default, needs ccache on PATH (§6) |
| `select.hysteresis` | champion replacement threshold; 1 = any improvement, 1.1 = must beat the champion by 10% (values < 1 are clamped to 1) |
| `guardrails` | `{enabled, allow_extra, deny_extra}` — extra command rules |
| `prompts` | `{generation_dir, goal, study, lesson, generation_boost}` — prompt templates. A project can override any default prompt block by placing `<name>.md` in `prompts/blocks/` (e.g. `output_format.md`), and set `prompts.generation_boost` to replace the built-in full-program tail (e.g. for unified-diff projects). |
| `skills` | `{analyze, dedup, deepwork, autofix_build, lessons}` — optional brain features (§7, §9) |
| `data` | `{protected_files: [...]}` — files hashed before every stage; `edit_scope: ["fname", ...]` restricts which functions the LLM may change (§6); `max_changed_lines: N` — one-change diff guard: reject any candidate that touches more than N lines vs the champion (guardrail, not prompt; absent/0 = off) (§6) |
| `scores` | optional multi-score-type support (`types` + `active`) |
| `files` | (suggest-flow only) harness scripts + baseline bundled at CREATE time |

### Success goals — the project stops when it is DONE

A goal turns "run forever until it gets good" into "run until it gets good,
then stop". It is declared in the spec:

```json
"goal": {
  "when": {"metric": "proved_open", "op": ">=", "value": 2},
  "then": ["stop", "ping"]
}
```

| Key | Meaning |
|---|---|
| `goal.when.metric` | any metric declared in `metrics`, or the reserved `fitness` / `generation` |
| `goal.when.op` | `>=`, `>`, `<=`, `<`, `==`, `!=` |
| `goal.when.value` | the number to compare against (for a lower-is-better metric write `<=`) |
| `goal.then` | ordered actions to fire. Default — and an empty list — is `["stop", "ping"]` |

Semantics, precisely:

- **Checked against the CHAMPION, after every applied evaluation**, the
  baseline included. A candidate that satisfies the goal metric but loses on
  fitness is not the project's result and does not end the run. A goal the
  baseline already satisfies stops the project right away: there is nothing
  to reach, and you get the ping instead of a wasted budget.
- **An unmeasured metric is not met** — never an error. The early
  generations of a project legitimately lack some measurements, and a goal
  must not fire on a value that was never taken.
- **`stop`** (the default) stops the project: in-flight LLM streams are
  cancelled, workers are released, in-flight evaluations are recorded as
  cancelled, and the goal is latched in `state.json`, so **the next start
  does not resume it** — a finished project stays finished instead of
  quietly coming back with the boot. Pressing play explicitly does run it
  again; with the goal still latched it will not re-fire until the goal is
  edited.
- **`ping`** reports it: always an engine log line and a `goal_met` row in
  the project history, plus a Telegram message when that channel is enabled
  (§16) — sent before the stop, so the news never depends on the teardown.
- **Fires once per goal.** The latch is keyed by a signature of the goal, so
  while the same goal keeps holding you get exactly one ping and one history
  row. **Editing the goal re-arms it** (raise `value`, change the metric):
  the old latch no longer matches the spec, so the project is live again. A
  stale "met" is never reported for a goal that changed.
- **`then` is the extension point** (`IF GOAL MET THEN …`): `["ping"]` alone
  reports a milestone and keeps working. Action names are validated against
  the registry, so a typo like `"notify"` fails the spec loudly instead of
  silently disarming your stop.

#### A custom Telegram message (`then: ["telegram"]`)

Write the message in the spec — multi-line is fine — with `{variables}` the
engine fills in from the generation that reached the goal:

```json
"goal": {
  "when": {"metric": "proved_open", "op": ">=", "value": 2},
  "then": ["telegram", "stop"],
  "message": "🎯 {project} hit its goal at gen {generation} ({datetime})\n{detail}\nchampion {fitness} · {metrics}",
  "attach": ["champion", "llm_output", "prompt"]
}
```

| Variable | Value |
|---|---|
| `{project}` / `{project_id}` | project name / id |
| `{metric}` `{op}` `{value}` `{seen}` | the comparison that fired (`seen` = the value that satisfied it) |
| `{goal}` | the criterion, e.g. `proved_open >= 2` |
| `{generation}` | the generation that reached the goal |
| `{date}` `{time}` `{datetime}` | when it happened (local time) |
| `{fitness}` | champion fitness at that moment |
| `{metrics}` | every champion metric, `k=v` |
| `{detail}` | the engine's summary, e.g. `proved_open >= 2 (seen 3)` |
| `{actions}` | the actions this goal fired |

| Attachment | File |
|---|---|
| `champion` | the winning file (`projects/<id>/best/`) |
| `llm_output` | the winning generation's LLM reply, reasoning included (`runs/gen_NNNNNN/llm_raw.txt`) |
| `prompt` | the prompt that produced it (`runs/gen_NNNNNN/prompt.txt`) |

Numbers render the way you would type them (`{seen}` → `3`, not `3.00000`).
A missing attachment file is skipped, never fatal; an unknown variable or
attachment fails spec validation, so a typo cannot silently send blanks.  The
message needs the Telegram channel configured (§16) — without it the engine
logs that it skipped it.  `ping` remains the built-in one-line notice;
`telegram` is *your* message, and the two can be used together.

**From KAI** (so an agent can arm the whole thing, no JSON editing):
`SUCCESS` shows the goal (criterion, actions, message, attachments, and
`MET gen N on <date>` once it fired); `SUCCESS proved_open >= 2 THEN
telegram,stop` sets it; `SUCCESS MESSAGE` + lines + `END` writes the message
(`SUCCESS MESSAGE <text>` for one line); `SUCCESS ATTACH
champion,llm_output,prompt` chooses the files; `SUCCESS THEN ping` changes
only the actions; `SUCCESS CLEAR` drops message + attachments; `SUCCESS OFF`
removes the goal.  A wrong variable or attachment comes back as `ERR …`, never
as a message with blank spots.

Examples:

```json
"goal": {"when": {"metric": "proved_open", "op": ">=", "value": 2}}
"goal": {"when": {"metric": "ms", "op": "<=", "value": 10}}
"goal": {"when": {"metric": "generation", "op": ">=", "value": 500}}
"goal": {"when": {"metric": "fitness", "op": "<=", "value": 300}, "then": ["ping"]}
```

The first three stop the project (and ping) when 2 targets are proved, when
the benchmark drops under 10 ms, and after generation 500 respectively; the
last one only reports and keeps evolving.

**Finding the finished ones.** The projects list carries a `🎯 GOAL` filter
(click it to show only projects that reached their goal, with the count on
the chip), a **Goal** column showing *when* it was reached — the date, the
time and the generation (`Sep 17 05:08 PM gen 147`) — and a sort selector
whose *goal date (newest / oldest)* orders the list by that moment.  The date
is the wall-clock moment the generation that met the goal was evaluated, and
it is persisted in the project's state, so it survives restarts and is what
KAI prints too:

```
SUCCESS proved_open >= 2 THEN stop, ping [MET gen 147 @ 2026-09-17 17:08]
```

See them live: the pool rows in `GET /api/active` and every row of the
projects list (`GET /api/projects`) carry
`goal: {when, then, met, met_at, met_generation, detail}` (§20) — `met_at`
is the epoch time the listed date is rendered from — and KAI `SPEC` prints
the same criterion plus when it fired (`docs/KAI.md`).

**Not to be confused with** two other things called "goal": `prompts.goal`
is the goal TEXT handed to the model (§11), and a KAI `RUN <n>` /
`RUN FOR <secs>` budget (`docs/KAI.md`) is a run LIMIT. Those end a run by
schedule; this one ends it by achievement.

### Command placeholders

Harness commands use `{candidate}` (source path), `{artifact}` (build
output), `{project_dir}`, `{workdir}` (this generation's scratch dir).
They are substituted per generation.

### Fuzz gate — correctness on seeded cases, not just fixed tests

A verify step that checks a handful of fixed inputs can be fooled by a
"fast but wrong" candidate: correct on the test slice, broken elsewhere.
KAISEN ships a differential fuzz gate for exactly this:

- `kaisen/fuzzlib.py` generates a SEEDED case set per problem family
  (`int`, `pair_int`, `str`): boundary values (0/1, powers of two ±1,
  domain edges, empty string, ...) plus seeded random draws. Same seed →
  identical cases, forever — a failing case is reproducible exactly.
- Each project carries `fuzz_cases.json`: every input with its REFERENCE
  output (computed from a trusted reference at creation time).
- `harness/fuzz_verify.py` (a verify step) replays all cases against the
  candidate artifact and fails on the first mismatch with a
  machine-readable diagnostic:
  `FUZZ MISMATCH case=42 tag=rand:7 input=[...] expected='...' got='...'`
  (plus `FUZZ CRASH` / `FUZZ TIMEOUT`). Compare modes: `exact` (default),
  `sorted_lines` (order-free output), `float_last` (measured values,
  relative tolerance 1e-6).

### Project factory — algorithm × language campaigns in one command

`FACTORY` (KAI) / `kaisen/factory.py` generates a full campaign: 25
algorithm families × every language in the framework registry
(§19 — 23 languages: C, C++, CUDA, Python, Java, JavaScript, TypeScript,
C#, Go, Rust, Kotlin, Swift, PHP, Ruby, R, Zig, Scala, Dart, Haskell,
Lua, Perl, Shell, D). Languages whose toolchain is missing on THIS
machine are skipped at registration and reported (`NO TOOLCHAIN (skipped): …`)
— they are never shipped broken; a machine that has the toolchain gets
them proven by the same self-check. The original ten problems (prime
counting, popcount, GCD, Fibonacci mod, divisor count, Collatz stopping
time, range sum, string reverse, palindrome check, run-length encoding)
are joined by fifteen: integer math (primality, integer sqrt, digital
root, trailing zero bits, total prime factors, nth prime, happy-number
steps, modular exponentiation), strings (Levenshtein distance, LCS
length, longest palindromic substring, KMP prefix function, Caesar shift)
and lists (maximum subarray sum, count inversions). Every project ships a
naive baseline, its own build/fuzz/score harness and a seeded fuzz gate
(string-pair, triple-argument and list problems use the `pair_str`,
`triple_int` and `intlist` input families). Before registration, the
factory PROVES each project works: the baseline must build, pass its full
fuzz gate against the reference, and score — broken combinations are
reported, never shipped. C builds compile with
`-Werror=implicit-function-declaration`, so a missing `#include
<stdlib.h>` (which makes gcc assume 32-bit returns for `atol` & co.)
fails the build instead of shipping a binary that truncates large inputs.

**Timeouts — empirical, overridable.** Each project's build and execution
timeouts come from trial runs on the machine that provisions it (every
baseline is built and timed before registration; see
`factory.LANG_BUILD_TIMEOUT` / `LANG_CASE_TIMEOUT`). Policy caps: **2 min
max compile, 10 min max execution** — a project can never be given more.
The user/agent can dictate the expected times two ways:

- KAI: `FACTORY … BUILD_TIMEOUT <s> CASE_TIMEOUT <s>` (per run)
- GUI → Settings → *Factory timeouts* (persisted in `config.json`
  `factory`; applies to every future FACTORY run unless a flag overrides)

Blank/null = per-language empirical defaults. Slow-interpreted projects
(notably shell) also get scaled workloads and fuzz domains so their full
gates stay inside the caps — measured, not guessed.

### Campaigns — run every project to N generations, resumably

`python3 -m kaisen.campaign [TARGET n] [PARALLEL k] [POLL s] | STATUS | STOP`
drives every registered pool project to `n` scored generations each
Progress lives in `campaign.json` anchored to each project's iteration
history (and engines persist in `engine_pool.json`) — kill the driver or
restart it mid-campaign and it resumes exactly where it left off.
Semantics match KAI `RUN <n>`: only scored generations (fitness measured)
count toward the target — failed attempts never burn budget. The driver
adopts projects registered in the pool mid-campaign (a live `FACTORY`
scale-up is picked up on the next poll, no restart), and if a project's
history shrinks below its anchor (e.g. `FACTORY FORCE` wiped its runs) it
re-anchors at the new start instead of replaying ghost generations.

    python3 -m kaisen.campaign TARGET 100 PARALLEL 6   # supervised run
    python3 -m kaisen.campaign STATUS                  # per-project progress
    python3 -m kaisen.campaign STOP                    # pause engines, keep state

### Bug capture & triage — separate candidate noise from tooling bugs

Every stage failure of a running campaign project is appended to
`campaign_bugs.jsonl` (exactly once per generation — anchored, restart-
safe). `python3 -m kaisen.triage [--limit N]` groups the rows by
(project, outcome, signature) and splits them:

- **HARNESS SUSPECTS** — the same stage failing the same way ≥3
  generations in a row. The LLM cannot fix a broken toolchain or spec;
  these are KAISEN bugs (this heuristic caught the factory's empty-
  harness payload on its first live run).
- **CANDIDATE noise** — expected: a generation's code wrong on one fuzz
  input, or invalid syntax. Each group carries a reproduction pointer:
  `runs/gen_NNNN/` plus the exact failing input.

---

## 6. The pipeline

The full life of one generation, end to end:

```mermaid
flowchart TD
    A["Generation N — prompt built from the project spec (per-tier template)"] --> B{"LLM routing: lowest tier that can do the job"}
    B --> C["Model reply (streamed; gpt-oss reasoning channel stripped from the captured answer)"]
    C --> D["Code extracted — largest fenced block, language-aware"]
    D --> E{"Guardrails: danger scan · length cap · diff guard"}
    E -- "rejected" --> H1["history row: rejected (no pipeline run)"]
    E -- "passes" --> F["Pipeline: build → verify* (fuzz gate vs baseline) → score*"]
    F -- "build fails" --> G["Autofix ladder 1–4: deterministic compiler fixes, ≤ max_tries turns, rebuilt after each"]
    G -- "fixed" --> F
    G -- "still failing" --> I{"LLM repair on?<br/>≤ llm_repair_max per generation"}
    I -- "yes" --> J["Candidate source + compiler error → LLM; reply danger-scanned, length-capped"]
    J --> F
    I -- "off / cap reached" --> H2["history row: build_fail"]
    F -- "verify or score fails" --> H3["history row: failure outcome (FUZZ MISMATCH / no_metrics / …)"]
    F -- "scored" --> K{"Fitness vs champion"}
    K -- "new best" --> L["Champion updated · Telegram/GitHub notify"]
    K -- "not better" --> M["history row: valid"]
    L --> N[("iteration history — campaigns count these rows")]
    M --> N
```

Every generation lands a row in the iteration history, scored or not —
that is what `RUN 50` / campaign targets mean. Campaign bug capture
(§5) mirrors the failure rows into `campaign_bugs.jsonl` for triage.
Per candidate: **build → verify* → score***. Each step runs as its own
process with:

- a **timeout** (per step),
- an **RSS memory limit** (`memory_limit_mb`),
- a **guardrail check before execution** (single choke point, §18),
- **protected-data verification after every stage**: declared data files
  are hashed up front; any modification by any step fails the run.

Steps may be harness programs (executables, typically `python3` scripts
in `harness/`) or **inline scripts** written directly in the spec
(python or bash — the GUI canvas edits these).

### Metrics & parse rules

Score steps print numbers; the pipeline parses them. Each score step can
declare **parse rules** — patterns/JSON keys mapping output to metric
values. If no rules are declared, the pipeline tries to synthesize them
from the metric keys. Extraction is resilient to LLM-written harnesses:
balanced-brace scanning, last-occurrence matching, and unified output
lines all work. If no metric parses, the generation fails with
`no_metrics` — a broken harness can never produce a false champion.
### Telemetry (live fields)

Harness programs can stream progress while they run:

```
KAISEN_PROGRESS rounds=12 best_so_far=0.3
```

Lines matching `telemetry.progress_token` are parsed and streamed to the
worker cards in real time. Score early-abort uses them: a candidate
whose live value already cannot beat the champion is killed mid-run.

### Step semantics

- `build` — produces the artifact. One step.
- `verify` — correctness gates. Every step must pass (exit 0).
- `score` — measurement only. Steps must NOT modify anything; the
  verify prompt teaches harnesses this, and the metric is what the
  pipeline parses.

**Two-stage scoring**: a score step may declare `stage: "confirm"` (vs
default `"screen"`). The confirm step's metric is what the engine uses for
selection — run a cheap screen slice first to filter, then confirm on a
bigger, robust slice so the champion is never crowned on screen-noise.
Early-abort only applies to screen steps.

**Spec freshness**: `PUT /api/projects/{pid}/spec` takes effect at the next
generation — the engine and its workers re-read project.json per generation,
so a timeout bump lands without a restart. STATUS shows the active
`spec_revision`. Harness programs run in temp copies; a SMOKE result is
persisted to `projects/<id>/smoke_results.json` and the daemon log, so a
smoke that outlives the client timeout is still readable afterwards.

**Build caching (opt-in)**: `engine.build_cache: true` makes the build step
run through a per-project ccache masquerade — the worker prepends a
`gcc/g++/clang` symlink dir (`projects/<id>/.kaisen_cache/bin`) to PATH and
sets `CCACHE_DIR`/`CCACHE_BASEDIR`/`CCACHE_MAXSIZE`, so unchanged
translation units reuse across generations instead of paying a full rebuild
for a one-literal change.  Requires `ccache` on PATH; falls back to plain
builds with a warning otherwise.  Off by default — keep it off for
non-deterministic toolchains (`cache: false` escape).

---

## 7. Autofix ladder

When a build fails, KAISEN repairs in four guarded stages:

1. **Deterministic compiler fixes** — parsed from the real error: missing
   includes ("did you forget…"), "did you mean" token fixes,
   `_GNU_SOURCE` for POSIX APIs, SIMD target-mismatch pragmas
   (`#pragma GCC target("avx2,fma")` / avx512), dropping `const` from
   static SIMD vector initializers, unescaping literal `\n`, rewriting
   `avxintrin.h` → `immintrin.h`. Applied one at a time, rebuilt after
   each; a fix that breaks a working build is reverted.
2. **Per-compiler nudges (every language)** — `kaisen/autofix/` is a
   package with one backend per language, each parsing THAT compiler's
   own diagnostics and doing exactly what it suggests (the same idea as
   the gcc fixer, but for every toolchain):
   - **rustc** — `expected \`;\` … add \`;\` here`, `unclosed delimiter`,
     `cannot find module or crate \`fmt\`` → `use std::fmt;`.
   - **go** — `unexpected EOF, expected }` (close the block),
     `undefined: fmt` → `import "fmt"`.
   - **bash/sh** — `unexpected EOF while looking for matching \`)\``
     (close the paren), `unexpected token \`fi\`` / `\`done\``
     (insert the missing `then` / `do`).
   - **node (JavaScript/TypeScript)** — `Unexpected end of input`
     (close the block).
   - **python (ast)** — `expected ':'` (append it), `expected an
     indented block` (insert `pass`).
   - **perl** — `syntax error` with an unbalanced delimiter.
   All nudge fixes are error-driven: one fix per turn, rebuilt after
   each, never re-applied, and reverted if a fix breaks a build that
   previously succeeded. Nothing replaces the compiler — it just does
   what the compiler told us to do. Languages without a backend (or
   without a local toolchain) fall through to the raw stderr.
3. **Python linter fixes** — pyflakes/ruff-backed repair for Python
   candidates.
4. **Custom fixer** — a project's own script
   (`skills.autofix_build: "harness/fixer.py"`), called with
   `<candidate> <artifact> <project_dir> <workdir> -- <build cmd…>`.
5. **LLM last-resort repair** — when 1-4 are exhausted and the build
   still fails, up to `llm_repair_max` (default 3) LLM rewrite passes
   with the real compiler error as feedback. Hardcoded guards: the reply
   is danger-scanned and length-capped (30k chars), only the candidate
   file may change, and the repaired code re-runs the FULL pipeline
   (build+verify+score) before it can count. Never on the user's
   baseline. Global switch: `config.json` → `autofix.llm_repair`.

**On by default**: shipped config has `autofix.llm_repair: true` and
`llm_repair_max: 3`, so a failed build always gets the compiler error fed
back to the model (source + stderr tail) unless you opt out.

**Candidate fallback** — a reasoning model often writes a working program
in an earlier ```` ``` ```` block while the final one is truncated/broken.
When a generation's build fails AND the deterministic autofix is exhausted,
KAISEN falls back to the **previous** candidate block and re-runs the
pipeline, up to `autofix.max_candidates` (default **3**; `1` = single-block
extraction). This recovers generations a one-block extraction would throw
away. Same knob via KAI: `AUTOFIX candidates <n>`.

**Per-run compile-loop knobs (KAI)**: `AUTOFIX tries <n> repair <n|off>`
sets, for the session's project engine, how many deterministic autofix
turns before giving up (default 5) and how many LLM repair attempts
(default 3; `off`/0 = deterministic autofix only, then fail). Overrides
`config.json` (`autofix.max_tries`, `autofix.llm_repair_max`) for that
engine's runs; `autofix.llm_repair: false` is the global off switch.

Per-project control: `skills.autofix_build` = `true` (default), `false`,
or a custom fixer path. The default engages the C-family fixer and the
per-compiler nudge backends; `false` disables all deterministic repair.

**Declarative + discoverable**: `engine.autofix: {tries, repair}` in
`project.json` is the spec-level way to set the same knobs; the effective
cap chain is KAI override > spec > config > built-in defaults, and STATUS
shows the active policy.  For mule runs the field-tested recommendation is
`AUTOFIX tries 2 repair off` — repair cycles mostly re-break files, so let
the cheap deterministic passes try, then fail fast instead of spending
LLM turns.

---

## 8. The engine (evolution loop)

One engine per running project; several engines form the pool.

**THE NEVER-GIVE-UP RULE.** KAISEN's premise is that there is always
something left to try. Every generation prompt — the default blocks AND
the tier boosts — must push the model to ATTEMPT a concrete improvement
even when the task looks insurmountable; "output the program unchanged"
is never offered as an escape hatch. A generation that returns the
champion untouched is a wasted slot, not a valid result. The rule binds
the auto-built project prompts too (GOAL/suggest and the factory): the
specs they write carry this same output contract, so a freshly created
project cannot be born with a give-up prompt. The only constraint that
outranks ambition is the contract: the attempted program must still
compile and honor the entry contract — try boldly, ship validly.

- **Producer threads** ask the LLM for the next candidate (prompt =
  project prompts + champion code + memory/lessons + tier-aware boost).
- **Workers — ONE shared pool, one fair queue.** Worker processes are
  process-wide (like the LLM orchestrator): every project's jobs go into
  ONE queue, and jobs are handed to free workers **in rotation between
  the projects that have work waiting** — the same fairness the LLM pool
  gives generations.  No project can hog the machine and none is starved.
  Twenty projects at once means twenty job SUBMITTERS, never twenty
  worker sets — the old per-engine pools scaled worker processes with the
  project count and could exhaust the machine.  A project's
  `engine.workers` is a MINIMUM the shared pool grows to; the global
  ceiling is `workers.max_count`, which is ALSO the bound on jobs
  outstanding (queued + running) in TOTAL — never per project.  Each
  worker's telemetry card names the project it is serving right now.

- **Generations are never queued.** A generation is a zero-second
  decision: producers wait for a ready LLM slot before creating a
  generation number, prompt, or session; once granted they build the
  prompt from the CURRENT champion and send it immediately. Only the WORKER
  JOBS they produce are queued, bounded globally as above. A slow harness
  (or a full backlog) can never turn into a stalled producer.
- **Worker resizes never lose jobs.** Adding workers is pure growth
  (the queue is untouched).  Removing a worker is graceful: it finishes
  its in-flight job and delivers the result, THEN exits.  A forced kill
  (or a crashed worker) re-queues the job it held with the same job_id,
  so the owning engine resolves the same generation when it completes.
  Shrinking the pool to zero leaves every queued job waiting for the
  next worker.
- **Baseline** — the user's original program is evaluated first; it is
  SACRED: never rewritten, never repaired, always available as the
  comparison point.
- **Champion selection** — weighted composite fitness with hysteresis;
  strict improvements (or factor improvements) replace the champion.
- **Dedup** — semantic-hash duplicate candidates are skipped.
- **Parallel generations** (`parallel_gens: k`) — this project may hold at
  most k LLM slots at once, sharing the champion. It is a slot/concurrency
  cap, NOT a queue of requests: waiting pipelines are lightweight slot
  waiters with no generation number, prompt, or session; when a slot is
  granted, the prompt is built from the CURRENT champion and sent
  immediately. Lowering the cap is graceful: already-running generations
  finish; retired pipelines only stop waiting/starting new work. The
  endpoint pool is SHARED: slot turns rotate between projects, and no slot
  is reserved to a project unless it sets `engine.reserve` (§9). The
  dashboard **PARALLEL GENS** chip additionally sets a pool-wide active
  generation target (see §9).
- **Pause/Resume/Stop** — per project; pause drains in-flight work
  cleanly.
- **Crash recovery** — the running pool (project + pipeline count) is
  persisted to `engine_pool.json` (gitignored) on every start/stop/
  parallel-generations change; the next daemon boot restores it automatically, so a restart no
  longer silently kills every in-flight run. Only real projects restore
  (temp/ is wiped at startup).
- **Workers** — add/remove/kill individually (GUI or API).
- **Prompt override** — replace the generation prompt mid-run without
  touching the spec.
- **Custom code** — hand-written candidates injected as generations
  (`Inject Custom Code`, `CANDIDATE` in KAI, or `POST /api/queue/custom_code`).
- **Edit scope** — `data.edit_scope: ["fname", ...]` restricts which
  functions the LLM may change; changes outside the set are rejected with
  outcome `scope_violation` before the pipeline runs (heuristic diff, §6).
- **One-change diff guard** — `data.max_changed_lines: N` counts how many
  lines a candidate touches vs the champion and rejects any that exceed N
  (outcome `diff_violation`). A guardrail, not a prompt: it makes "change
  ONE value" enforceable instead of just requested. Absent/0 = off.
- **Fuzzy basis** — `FUZZY <n>` (KAI) or `POST /api/engine/fuzzy` is opt-in
  prompt diversity: each generation's prompt is seeded with a random one of
  the top n scored iterations instead of the champion, plus the last 10
  scored outcomes as memory. Off by default; runtime only.
- **Baseline drift guard** — the engine hashes `data.baseline_source` into
  state.json; a change since the last run is logged loudly
  (`baseline_source_changed`) instead of scoring against a stale reference.
- **Retention** — opt-in `engine.retention {enabled, keep_last, keep_best}`
  prunes old `runs/gen_*` dirs (champion generation + in-flight always kept).
- **Valid-rate telemetry** — STATUS shows rolling valid-rate and per-outcome
  counts; a run gone toxic (90% build_fail churn) is visible at a glance.
- **Quiet benchmarking** — `workers.affinity` pins workers to cores and
  `workers.quiet` nices them, so score timings stop swinging with load on a
  shared box. Protocol: stop other engines → pin/median A-B runs → resume.
- **Outcomes** are recorded per generation in the iteration history:
  `ok` (new best), `valid`, `build_fail`, `verify_fail`, `no_metrics`,
  `no_code`, `llm_repair`, `scope_violation`, `baseline_source_changed`,
  `baseline_reeval`, `protected_data_modified`, `guardrail_denied` —
  visible in the GUI and via KAI `WAIT`/`STATUS`. Scored generations also
  get a diff summary (`runs/gen_NNNN/diff.json`) against the baseline for
  harvesting.
- **Baseline re-evaluation** — when `data/baseline_source` changes
  mid-run, the engine detects the hash change (`baseline_source_changed`),
  queues ONE re-evaluation through the real pipeline, and forces the
  result to become the champion (`baseline_reeval`), so selection never
  compares against a champion measured on the stale baseline.
- **Goal check** — after every applied evaluation (baseline included) the
  engine compares the champion against the project's success goal; a met
  goal fires its actions, by default stopping the project and pinging
  (§5). A stopped project is not auto-resumed on the next start, and the
  goal fires once until it is edited.

---

## 9. Memory, lessons, deepwork

Optional brain features, all per project (`skills`):

- **analyze** — the pipeline's per-stage output is analyzed.
- **lessons** — after a new best, the LLM writes a lesson (what worked);
  it joins the generation prompt. Stored in `lessons.txt`.
- **deepwork** — periodic multi-turn agent sessions that study the
  project's own data and write a memo steering the next generations.
  One fixed command set, identical for every project kind:
  `LIST` (top scored generations with the REAL metric columns, sorted by
  the metric direction), `DIFF` (what a generation changed vs the
  champion), `READ` (full candidate source), `PANDAS` (queries over the
  results store), `LESSON`, `MEMO`; the session ends with
  `<DEEPWORK_MEMO>`.  Profoundly guardrailed: the command set is
  hardcoded, generation arguments resolve to run folders only (paths
  never pass), and the pandas tool is expression-only AST — no
  statements, no builtins, no modules, and file-I/O methods
  (`to_csv`/`read_*`/`query`/`eval`/...) are rejected before evaluation.
  Parsing tolerates small-model mistakes — commands are found anywhere
  in the reply (a gpt-oss model typically writes "Let's do LIST 5."
  and then hijacks its own reply into its native tool-call channel),
  any case, `LIST: 10`, `READ-42`, trailing prose — and commands
  bundled with the memo still execute.  Junk matches are harmless:
  every tool validates its own arguments, and only successful READs
  count toward `min_reads`.  Memos land in `memos/`; the latest one
  feeds the generation prompt. (pandas is optional — the query tool
  errors gracefully without it.)
- **memory** — history blob + keyword trends feed the generation prompt.

---

## 10. KAI — the LLM-facing protocol

KAI is the line-oriented protocol that lets **another AI agent** use
KAISEN as an optimization sidecar. Two transports, same grammar:

- stdio: `python3 main.py --kai`
- HTTP: `POST /kai` (text in, text out)

Key commands: `PROJECT`, `STATUS`, `SPEC`, `RUN [n] [FOR secs] [WITH k]
[ON pid]`, `RUN ALL [FOR secs] [WITH k]`, `BUDGET` (and `BUDGET SERVER
[<sid>] [SET …]` for per-server usage budgets), `SCORE <path>`,
`FUZZY <n>`, `WAIT`, `PAUSE/RESUME/STOP`, `BEST`, `GEN <n>` (full
per-generation log: prompt + raw reply + program + diff), `SMOKE`,
`BASELINE`/`END`, `CANDIDATE`/`END`, `SNAPSHOT`, `SERVERS`, `MODELS
[skill]` (scoreboard), `TOOLCHAINS`, `MODELCHECK`, `LOGS [pid]`,
`AUTOFIX`, `GOAL`, `ACCEPT`, `CREATE`, `ESTIMATE`, `HELP`,
`QUIT`.

Reliability contract: every reply starts `OK` or `ERR`; parsing is
deliberately tolerant (LLMs decorate commands with quotes, `CMD:`,
`OK?` prefixes — all accepted); engine operations are per-project; an
error never kills the session and always says what to do next.

Run budgets: `RUN <n>` = stop after n scored generations; `RUN FOR <secs>`
= time budget that only burns while the engine runs (paused time excluded);
both = whichever comes first. `RUN ALL [FOR <secs>] [WITH <k>]` starts every
pool member at once — same budget and pipeline count each, and everything
about multi-engine mode is optional. `BUDGET` shows the in-flight budget
(single or per-project table). `STATUS` shows the pool utilization line
(`LLM PIPELINES x/y active (z/y slots in flight)`) so you can see how much
of your capacity is actually in use: x/y counts the pipelines of RUNNING
engines (a paused one holds none), z/y counts requests in flight across the
servers — server-wide, so a paused pool can still show busy slots when
another tool is using the same endpoints. `SCORE <path> [ON <pid>]` scores an arbitrary
file through the full pipeline with no engine. `FUZZY <n> [ON <pid>]` is
opt-in prompt diversity: each generation's prompt is seeded with a random
one of the top n scored iterations (plus the last 10 scored outcomes as
memory) instead of the champion — off by default, runtime only.

Full grammar, alias table, and session semantics: [`docs/KAI.md`](docs/KAI.md).

Typical sidecar session:

```text
PROJECT md5-speed
BASELINE c
<code>
END
GOAL make this 2x faster without changing the output
ACCEPT hot-loop-fast
RUN WITH 3
WAIT 600
BEST
STOP
```

---

## 11. Building projects from words (GOAL / suggest)

`GOAL <words>` (KAI) or "AI build my pipeline" (GUI) runs the suggest
loop: a conversational multi-step flow that interviews you, writes the
baseline, designs the harness (driver step for library-style code with
no `main`), assembles the spec, and validates it for real before
anything is created. (The **success goal** of §5 is a different thing:
this flow builds a project *from words*, that one ends a project
*by achievement*.)

- **structure validation** — every required field, step shapes,
  metric schema;
- **guardrail scan** — every pipeline command;
- **score probe** — the score step is executed against a fast
  stand-in candidate and must actually parse a metric;
- **smoke run** — the whole pipeline runs on the baseline in a temp
  copy with capped timeouts;
- **spec repair** — validation failures loop back to the LLM with the
  errors (REVIEW step: you approve the corrected spec).

The verify prompt requires **dense sweeps** (1000+ points across the
input range, max-error reporting) so a champion cannot pass on a
handful of lucky test points. Only then does `ACCEPT` instantiate the
project (data files are copied, never moved; the original stays
untouched).

---

## 12. LLM servers & routing

Servers are managed live in Settings (persisted in `config.json`).

Each server carries: `type` (`llama` = raw `/completion`, or
OpenAI-compatible chat), `url`/`base_url`, `model`, `params`,
`chat_template`, `max_concurrent`, timeouts, `payload_template`,
`spawn_cmd`, `local`, and the **routing profile**:

| Field | Meaning |
|---|---|
| `local` | whether the endpoint may be probed freely (GET `/health`/`/slots`/`/props` — zero tokens). Defaults from `type` (llama = local, openai/remote = remote); an explicit `true`/`false` wins |
| `tier` | `tiny` / `small` / `large` |
| `priority` | fill order inside a tier: the highest-priority endpoint is filled to its `max_concurrent` BEFORE the next priority bracket is used (higher first) |
| `context_window` | the server's real context (informational) — auto-corrected at startup, see below |
| `smartness` | 0-10 score (tier defaults: tiny 2, small 5, large 8) |
| `cost_in` / `cost_out` | $ per 1M tokens (local servers = $0) |

**Startup capability check.** `max_concurrent` and `context_window` are
manual registry entries and they drift (a box restarted with different
flags).  At every boot, KAISEN probes each LOCAL server — GET `/slots` +
GET `/props`, free, no tokens — and corrects the registry: a configured
concurrency above the real slot count is clamped down and persisted
(never raised — a deliberate under-subscription is respected), and
`context_window` is set to the real `n_ctx`.  The correction is logged
as `[KAISEN][capability] <sid>: …` and written back to `config.json`, so
the Servers panel shows what the boxes actually run.  Remote endpoints
are never probed.  Health probes and server-add learn the same facts, so
boxes that come online later get corrected too.

**Routing is cost-first**: every request picks the LOWEST tier that can
do the job, then priority.  Among EQUALS (same tier + priority — e.g.
three identical local boxes) a shared round-robin cursor rotates the pool,
so sequential calls spread across EVERY server instead of hammering the
first one; current load breaks any remaining ties. Busy servers fall
through so the pipeline never stalls; if no qualifying server is free,
it falls back to any usable server rather than deadlocking. Servers
have live state: inflight counters, bans with cooldown, one-shot
reachability probes, per-server stats (requests, failures, tps).

### Parallel generations SHARE the pool (one generation per project turn)

`engine.parallel_gens: k` sets the maximum number of LLM **slots** a project
may hold at once — NOT a number of generation requests to queue. There is
**no generation queue**: a pipeline waiting for capacity is only a slot
waiter (no generation number, prompt, session, or directory exists yet).
The moment a slot is granted, the prompt is built from the CURRENT champion
and sent immediately. The endpoints are **shared, always** — a slot is
granted for ONE generation and released the moment the stream ends, so no
project can park on an endpoint:

**Pool-wide PARALLEL GENS target (dashboard chip).** Calling
`POST /api/engine/parallel_gens` without `project_id` sets the maximum
number of **active generations across all projects** and applies the same
per-project cap to every running engine. Lowering it is graceful:
already-running generations continue to completion; no new generation starts
while total active > target. Once active drains below the target, the normal
fair level-fill resumes with `min(configured server slots, target)` as the
slot budget (1 per waiting project, then 2, 3, ...), so existing generations
above the new target are never cancelled. The target is persisted in
`engine_pool.json` and restored before engines start.

- **Nothing is reserved, nothing is capped (by default).** One project with
  `parallel_gens: 6` and six endpoints runs six generations at once; ten
  projects on the same six endpoints ROTATE their generations (a project's
  generation, then the next project's, …), so no project is starved and no
  project takes the pool.
- **A freed slot is used at once.** Availability is the live
  `acquire()` (inflight < real capacity): the moment a generation ends, the
  waiting project streams on that endpoint — there is no "server that does
  not work" state (queued work next to idle slots). Waiting pipelines are
  slot waiters only; no generation, prompt, or session is queued.
- **A turn that cannot be used is spent, not held.** If the project at the
  front of the queue cannot use the free capacity (its skill/tier filters
  those endpoints out, or it hit its own `max_parallel`), its attempt ends
  its turn and the project behind it is served.
- **Endpoints are never over-subscribed.** An endpoint's real capacity is
  `min(max_concurrent, detected llama.cpp /slots count)`; when every slot in
  the pool is streaming, a producer waits for a ready slot without creating
  a generation or prompt, and starts immediately when a slot frees using the
  champion current at that moment.
- **Affinity, not ownership.** A generation returns to the endpoint its
  pipeline last used while that endpoint is free (the box already holds its
  prefill/KV); when it is busy or offline, the generation streams elsewhere.
- **Plain callers are unaffected.** Requests without a pipeline key
  (repair, suggest, deepwork) keep the per-request pick and are not counted
  as a project in the service queue.

- **Pill tps is the current generation's speed, measured over a 3 s
  window.** A session's tps is (tokens in the last window) / (window): the
  queue wait, the prefill and the EARLIER part of a long generation are not
  part of the number, so the pill shows what is streaming RIGHT NOW and a
  stall shows up immediately.  It reports `0.0` until a real window exists
  (the first ~0.2 s) — never a made-up ramp, and never the wrong rate for a
  short generation; a bound session in prefill shows a green LED with
  `prefill` instead of a misleading `0.0 tps`.

#### The two OPT-IN knobs (per project, both off by default)

| Spec key | Meaning |
|---|---|
| `engine.max_parallel: N` | **Spend cap.** This project never has more than N generations in flight at once — set it when you do not want one project to use the whole pool. A capped project still gets its turn and never blocks the others. `null`/absent = no cap. |
| `engine.reserve: true` | **Reservation.** This project HOLDS its endpoints across generations (`parallel_gens` slots), so its pipelines always have a server and another project cannot take those slots. Released when the engine stops, pauses or shrinks `parallel_gens`, and re-assigned if the endpoint goes offline. Default `false` — the pool stays shared. |
| `engine.max_workers: N` | **Worker spend cap.** At most N of this project's jobs run at once (its jobs still queue freely, it is never a generation throttle). `null`/absent = no cap — its jobs share the pool one per turn. |
| `engine.reserve_workers: K` | **Guaranteed worker slots.** This project is served up to K concurrent jobs WITHOUT waiting for its turn in the rotation — for a project that must keep making progress while others flood the pool. `null`/absent = none, the pool stays shared. |

Both are settable at runtime: `POST /api/engine/parallel_gens`
`{"project_id", "parallel_gens", "max_parallel"?, "reserve"?}`.

`ESTIMATE <in> [out]` (KAI) or the Servers panel shows per-server
time/cost for a call of that size before you commit.

### Resilience — why a slow box no longer loses half its generations

Three field failure modes are handled explicitly:

- **Silent prefill ("it fills but never generates").** A llama.cpp server
  sends NOTHING while it processes the prompt; on a slow machine that can
  take minutes. By default there is **NO before-first-token limit**: KAISEN
  waits as long as the server needs and accepts the output whenever it
  arrives — a slow box must not lose generations to a client-side timeout
  guess (earlier versions killed slow-but-working prefills; that made
  generations "not get counted" in the field). If you want protection
  against a truly hung server, set `llm.first_token_timeout` (>0 s):
  silence past that cap fails fast with a diagnostic, and for llama.cpp a
  `/slots` poll says whether the server shows visible work. Between tokens,
  `nodata_timeout` still applies, so a stalled decode fails fast either
  way; a stream that keeps producing tokens is never cut off by a total
  time budget.
- **Server death mid-stream.** If the process crashes while streaming
  (OOM is common with several instances on one GPU), the error is reported
  as such (`stream` kind) and the server is marked offline — but see next.
- **Offline servers come back automatically.** A background loop re-probes
  every offline-but-active server every `llm.reprobe_interval` seconds
  (default 30; `GET /health` for llama.cpp, `GET /models` for OpenAI-type).
  Restart the crashed instance and it rejoins the pool on its own — no GUI
  toggle needed. Reachability + ban state is shared process-wide, so every
  engine/pipeline sees one truth per endpoint instead of each re-hammering
  a dead server.

Error kinds drive the reaction: `connection`/`stream` → offline + ban;
`auth` (401/403) → **stays online** (the server answered — fix the key),
longer ban; `timeout`/`http` → ban only, never marked offline. The GUI
server panel shows per-server `last_ttft` (time to first token) and
`prefill_tps` so "how long does filling take on this box" is visible.

For raw `/completion` servers, `chat_template` selects the model's native
chat format (`auto | gptoss | chatml | qwen | llama3 | llama2 | gemma |
mistral | deepseek | none`).  `auto` infers from the model name; use
`"type": "openai"` with a llama.cpp `--jinja` server to skip this
entirely.  See [`docs/MODELS.md`](docs/MODELS.md) for the compatibility
matrix and field notes.

### Tuning inference quality

**Temperature.** Per-server `params.temperature` is passed straight to the
endpoint — there is no framework-level override. Leave it **blank** (no key
in `params`) and the server's own model default applies; for gpt-oss that is
**0.65** (the sampling set baked into the model file, visible on llama.cpp
via `GET /props`). The first-run wizard no longer bakes a value in — its
*Inference params* field may stay empty, and the Add-server modal's JSON
field accepts anything (`{"temperature": 0.6, "top_p": 0.9, …}`). For code
generation, stick to the model's recommended range (gpt-oss: ~0.6–0.7);
higher buys novelty at the cost of more build failures the autofix ladder
then has to absorb.

**Reasoning (does the model think during code generation?).** Yes — for
hybrid-reasoning models like gpt-oss, and now reliably: KAISEN opens every
raw prompt in the model's **native chat format** (`chat_template: auto`
resolves to `gptoss` for gpt-oss names), which is what puts the model into
its analysis channel. The thinking stream stays visible live in the GUI,
but everything up to the final-channel marker is stripped from the captured
answer, so reasoning can never pollute the extracted code. Control how much
the model thinks with `params.reasoning_effort`: `low` / `medium` /
`high` (llama.cpp accepts it per request; on gpt-oss-20b: low ≈ fastest,
high ≈ most deliberation — field-tested at high). One budget note: thinking
tokens consume the same output cap as the answer (`n_predict`, or
`llm.max_tokens` when unlimited), so leave headroom if you cap outputs and
run high reasoning.

### Usage budgets — don't let a frontier model bankrupt you

Per-server, always **optional**: declare how many tokens / generations a
model may consume inside a reset window, and KAISEN stops routing to it
when the limit is reached until the window rolls over. This is the
"1M free tokens every 3 hours" safety valve.

```json
"budget": {
  "max_tokens": "1M",        // or 1000000 / "1,000,000" / "2.5M"
  "max_generations": 50,     // LLM calls; hard safety limit; 0 = off
  "reset": "3h"              // 30s | 5m | 12h | 3d | 1w | 12:00:00 (= 12h)
}
```

- **Parsing is forgiving.** Tokens: `1000000`, `1M`, `1,000,000`, `2.5M`,
  `500K`. Reset (spanning days): `30s`, `5m`, `12h`, `3d`, `1w`, or
  clock-style `12:00:00` (= 12 h), `01:30:00` (= 90 min), `12:00`.
- **Counts are real**, not estimates: tokens observed on the wire
  (streaming included) plus one generation per LLM call.
- **Behavior when exhausted:** the server drops out of routing; other
  servers take the load. If **every** active server is exhausted,
  generations wait until one resets — the pool never silently exceeds
  the allowance.
- **Reset is a rolling window** anchored at first use; absent `reset`
  makes a limit a one-shot cap that never rolls.
- **Configure via** GUI → Settings → LLM Servers → **budget** button on a
  server row, or KAI `BUDGET SERVER <sid> SET max_tokens 1M reset 3h`
  (status: `BUDGET SERVER` / `BUDGET SERVER <sid>`). Empty fields clear
  a limit; all empty = unlimited.

Sensible defaults the UI suggests: `reset` defaults to `3h`; leave
`max_tokens`/`max_generations` blank for unlimited. A budget is
per-server, independent of routing tier, and never gates **local** free
endpoints unless you configure one — it only bites where you set it.

Secrets: `KAISEN_SERVER_<ID>_API_KEY` (env, per server) or
`KAISEN_OPENAI_API_KEY` (fallback). Never written back to config.

---
## 13b. Model scoreboard — which model does which skill best

Every LLM call is attributed to a **(model, skill)** pair and scored:

- **attempts** — completed calls for that skill (plus accumulated $,
  estimated from the per-Mtoken prices);
- **one-shot** — first-try success with NO corrective loop: a
  generation that passed the pipeline without autofix/repair, a repair
  that fixed the build in one pass, a suggest that validated without
  repair rounds, an agent that completed its mission;
- **win** — the skill's end goal achieved: a generation that became the
  champion, a repair that unblocked a build, a suggest that produced a
  usable spec.

Skills: `generation`, `llm_repair`, `suggest`, `agent`,
`deepwork`, `lesson` — the scoreboard grows with real work. See it in
Settings → LLM Servers → **Model scoreboard**, or via KAI `MODELS
[skill]` / `GET /api/llm/modelstats`. Persisted in
`config.json.skill_stats.json` (gitignored).

Two consequences, both config-driven:

- **Per-skill allowlists** — `llm.allowlists = {"suggest":
  ["frontier-70b"], "llm_repair": ["tier:tiny", "tier:small"]}`. Entries
  are server ids or `tier:<tier>`; a skill with a list may ONLY use
  those models. "CREATE may use frontier models; autofix never" is one
  line.
- **Adaptive routing** — `llm.routing: "adaptive"` ranks each skill's
  eligible models by measured quality-per-dollar (one-shots and wins
  per $, smoothed); `"cost"` (default) keeps the tier-first policy.
  `min_tier` and allowlists always apply first — they are hard rules,
  adaptation only reorders within what is allowed.

In time the scoreboard answers the two questions that matter with many
models: what does what best — and what is better to just not use.

---

## 13. The project agent

The per-project Agent runs a multi-turn tool loop
hints on malformed tool calls). Tools:

- `read_spec`, `read_history`, `read_champion`, `read_lesson`,
  `read_file` — inspect everything;
- `run_smoke` — run the real pipeline on the baseline;
- `update_spec` — edit the spec; guardrail-scanned and rejected with
  reasons when invalid.

Every mutation takes a snapshot first.

---

## 14. Snapshots

Every agent/config mutation snapshots the project (or the global
config) first. Settings → Snapshots: list by reason/date, restore with
one click. KAI: `SNAPSHOT LIST|TAKE|RESTORE <id> [ON <pid>]`. Stored in
`.kaisen_snapshots/` (gitignored, pruned automatically).

Restoring a snapshot does **not** reset `seen_hashes.json` — the visited
set is deliberately excluded so code already scored is never re-evaluated
(the memory of what was tried survives the undo of everything else).

---

## 15. Notes

A project-wide scratchpad: color-coded notes, archive, drag-reorder,
comments, and an LLM similarity check that flags near-duplicates.
Backed by `notes.json` (gitignored).

---

## 16. Telegram & GitHub

- **Telegram** — new-best notifications (`🏆 NEW BEST — <project>`: the
  project name leads the message, because the channel is pool-wide and a
  bare `gen N` says nothing about which run improved) with metric
  details, optional file upload — and `🎯 GOAL MET` when a
  project reaches its success goal (§5): the criterion, the champion
  fitness and the fact that the project was stopped, sent before the stop
  so the news never waits on teardown. Env-first secrets:
  `KAISEN_TG_TOKEN`, `KAISEN_TG_CHAT_ID`.
  A new best is announced only for a GENERATED candidate: a baseline (and
  its re-evaluation after a restart) merely proves the starting code — it
  becomes the champion silently, the log says `baseline —`, the channel
  stays quiet.  Nothing is pinned: a pin outlives the news it points at.
- **Where the bot token and chat id live** — both are SECRETS (who the bot
  is, and where it talks): the Settings fields write them to `secrets.json`
  (0600, gitignored), **never** to `config.json`, and `KAISEN_TG_TOKEN` /
  `KAISEN_TG_CHAT_ID` win over both.  Values an older install left in
  `config.json` are moved into the secrets file at startup.  The API only
  ever returns `********` plus their source (`env` / `secrets.json`), so the
  GUI cannot read them back.
  **Check** next to the field asks Telegram's `getMe` ON DEMAND — once, when
  you click it, not on every keystroke — and answers `✔ works — @your_bot` or
  Telegram's own error (`✖ Unauthorized`).  It only *verifies*: the token is
  saved when you press **Apply Changes**, and if you try to leave Settings
  with unsaved edits the dashboard asks first (*Apply & leave* / *Discard &
  leave* / *Stay*).  A **Load from env** button appears when
  `KAISEN_TG_TOKEN` is set: it copies the env token into `secrets.json` so it
  keeps working once the variable is gone (the value is never shown in the
  browser).
- **The same from KAI** — `TELEGRAM STATUS` (token set? from where? chat id?
  ready?), `TELEGRAM LOAD` (env → secrets.json), `TELEGRAM CHECK` (getMe),
  `TELEGRAM CHAT <id>` (destination).  `TELEGRAM TOKEN …` is refused on
  purpose: a secret typed into a session lands in its transcript, so the
  command names the right path instead.
- **Goal messages** — a project can send a custom message when its goal is
  reached, with the winning file, the LLM reply and the prompt attached
  (§5, `then: ["telegram"]`).
- **GitHub upload** — per project (`github` spec block): the champion
  is uploaded to a repo/branch/path with a README report when a new
  best is found. Token via `KAISEN_GITHUB_TOKEN`.

---

## 17. Configuration reference

`config.json` (gitignored; auto-created from defaults on first run).
Complete reference — copy from `config.example.json`:

| Key | Default | Meaning |
|---|---|---|
| `server.host` | `127.0.0.1` | dashboard bind (loopback; §18) |
| `server.port` | `8910` | dashboard port |
| `server.api_key` | `""` | optional server password (Bearer/Basic); empty = no auth; env `KAISEN_API_KEY` wins (§18) |
| `llm.read_timeout` | `1200` | read timeout (s) for NON-streaming LLM calls; streaming silence is governed by `first_token_timeout` / `nodata_timeout` (§12 resilience) |
| `llm.connect_timeout` | `15` | connection timeout (s) |
| `llm.nodata_timeout` | `120` | max silence BETWEEN tokens (s): a stalled decode fails after this long (§12 resilience) |
| `llm.first_token_timeout` | `0` | max silence BEFORE the first token (s); **0 = no limit** — wait as long as prefill needs (default). Set >0 to hard-fail on a hung server (§12 resilience) |
| `llm.max_retries` | `3` | per-server retries |
| `llm.retry_backoff` | `2.0` | backoff multiplier |
| `llm.reprobe_interval` | `30` | how often offline servers are re-probed in the background (s); 0 disables — a crashed llama.cpp that comes back rejoins the pool automatically |
| `llm.max_tokens` | `0` | framework cap on UNBOUNDED generation output. **0 = no cap (default)** — call the model as-is; a thinking model legitimately emits thousands of reasoning tokens before the answer, and a low default truncates the thinking block (the reply never reaches `</think>`/the final channel, looking like no-code). The server's own context budget applies server-side. Set >0 only to enforce a hard ceiling |
| `llm.active_ids` | `[]` | which servers are active (checkbox set) |
| `llm.servers` | `[…]` | the server registry (§12) |
| `llm.routing` | `"cost"` | `"cost"` (tier-first, default) or `"adaptive"` (best measured score-per-$ per skill, within allowlists) |
| `llm.allowlists` | `{}` | per-skill model allowlists: `{"suggest": ["frontier-70b"], "llm_repair": ["tier:tiny"]}` — entries are server ids or `tier:<t>` |
| `llm.servers[].budget` | `null` | per-server usage budget (optional): `{max_tokens, max_generations, reset}` — caps tokens/generations inside a reset window; an exhausted server drops out of routing until it rolls over (§12 usage budgets) |
| `workers.default_count` | `4` | worker processes in the SHARED pool (process-wide — every project's jobs drain through the same queue).  This is the STARTUP default: resizing the pool from the dashboard's worker chip or KAI (`WORKERS <n>`) is REMEMBERED across restarts (`engine_pool.json`), and Settings → General shows `now: N` when the running size differs from this one |
| `workers.max_count` | `32` | hard global ceiling on worker processes AND the bound on jobs outstanding (queued + running) across every project |
| `workers.affinity` | `""` | pin worker processes to cores (e.g. `"0,2"` or `"1-3"`) — empty = no pinning (§17 quiet benchmarking) |
| `workers.quiet` | `false` | run workers at lower priority (nice +10) so scorers don't starve the dashboard/LLMs |
| `engine.start_paused` | `true` | new engines boot paused |
| `engine.default_parallel_gens` | `1` | maximum LLM slots per project at start (project spec > config > 1); a slot cap, not a pre-queue |
| `telegram.chat_id` | `""` | NOT used: the chat id is stored with the token — `secrets.json` (0600, gitignored) or `KAISEN_TG_CHAT_ID` — because it identifies who receives the messages.  Settings → Telegram writes it there; a value an older install left in `config.json` is migrated at startup |
| `safety.global_off` | `false` | requires `KAISEN_SAFETY_OFF=1` too (§18) |
| `autofix.build_enabled` | `true` | default for NEW projects |
| `autofix.max_tries` | `5` | deterministic autofix turns before giving up on a build |
| `autofix.llm_repair_max` | `3` | LLM repair passes per generation when the deterministic fixer is exhausted |
| `autofix.llm_repair` | `true` | LLM last-resort repair gate (§7) |
| `autofix.max_candidates` | `3` | how many code blocks from ONE reply to try, latest-first, when a build fails after the deterministic autofix is exhausted (§7). `1` = single-block extraction. KAI: `AUTOFIX candidates <n>` |
| `onboarding.done` | `false` | wizard state |
| `factory.build_timeout` | `null` | max compile time (s) for new FACTORY projects; null = per-language empirical default, cap 120 (§5) |
| `factory.case_timeout` | `null` | max execution time (s) per fuzz case for new FACTORY projects; null = per-language empirical default, cap 600 (§5) |
| `debug_logs` | `true` | verbose engine logs |

CLI: `--project ID`, `--no-server`, `--host`, `--port`, `--kai`,
`--workers N`, `--parallel-gens K`.

---

## 18. Safety model

Hardcoded, absolute, and — for the one escape hatch — double-gated:

- **Guardrail choke point** — every pipeline command is checked before
  execution (single choke point in the pipeline runner). Denied:
  process spawning/`shell=True` escapes, file destruction, network
  egress, `exec`/`eval`, and per-language patterns for shell scripts.
  Extra allow/deny rules per project via `guardrails`.
- **Candidate & repair scans** — custom code and LLM-repair replies are
  danger-scanned and length-capped before they can run.
- **Protected data** — declared data files are hashed before every
  stage; any modification fails the run.
- **Resource limits** — per-step timeouts + RSS memory limits; score
  early-abort kills provably-worse candidates mid-benchmark.
- **The user baseline is sacred** — never rewritten, never repaired.
- **Global off** — requires BOTH `config.json` →
  `safety.global_off: true` AND environment `KAISEN_SAFETY_OFF=1`.
  Never toggleable from the GUI.
- **Network exposure** — no authentication by default; bind stays
  `127.0.0.1` (loopback only). Setting `server.host` to `0.0.0.0`
  exposes the full control surface to your LAN — only on a trusted
  network. Optional server password: `server.api_key` in config.json
  (env `KAISEN_API_KEY` wins) — browsers get a standard Basic-auth
  password prompt (any username, the key as password), API clients send
  `Authorization: Bearer <key>`.
- **Secrets** — env-first; `secrets.json` is 0600 and gitignored; API
  keys are never persisted back into `config.json`.

---

## 19. Languages

23 languages, one registry (extensions, code fences, guard patterns):
c, cpp, cuda, python, java, javascript, typescript, csharp, go, rust,
kotlin, swift, php, ruby, r, zig, scala, dart, haskell, lua, perl,
shell, **d** — plus aliases (`c++`, `py`, `js`, `cs`, `bash`, `dlang`, …).
The gcc/nvcc compiler-hint autofixer applies to the C family (c/cpp/cuda);
Python gets the linter fixer; every other language has its own per-compiler
nudge backend (§7) — one per language, 20 of them (rust, go, java, kotlin,
scala, swift, zig, dart, haskell, d, csharp, typescript, shell, node,
perl, php, ruby, r, lua, python) — each parsing that compiler's own
diagnostics and transforming them into a correction attempt; the rest of
the languages are covered by those. D uses the `dmd`/`ldc2`/`gdc`/`rdmd`
toolchain, which is on the guardrail launcher allowlist. The project
factory (§5) covers all 23: baselines exist for every language, and each
machine provisions only what it can build (preflight skip + report).

---

## 20. HTTP API (for AI agents)

The GUI itself is an HTTP client; everything is available over
`/api/*`. Highlights:

- `GET /api/projects`, `POST /api/projects` (create, guardrail-scanned;
  `"temp": true` creates under `temp/`), `GET /api/projects/{pid}/spec`,
  `PUT` (update), `GET /api/projects/{pid}/best` (champion source + metrics,
  works for temp projects too), `GET /api/projects/{pid}/gen/{n}` (the full
  per-generation log — prompt + raw LLM reply + extracted program + diff),
  `DELETE /api/projects/{pid}` (409 while its
  engine runs), `POST /api/projects/{pid}/smoke`
- `POST /api/projects/suggest`, `POST /api/suggest/status` — the GOAL flow
- `GET /api/active` — selected engine snapshot + `engines[]` pool
  (every pool row carries its `goal`: `{when, then, met, met_generation,
  detail}`; the selected engine's snapshot exposes the same under
  `state.goal`)
- `POST /api/engine/switch|start|stop|pause` — pool controls
  (all take `project_id`)
- `POST /api/engine/parallel_gens` — slot-concurrency cap, not a generation
  queue; prompts are built from the current champion only after a slot is
  granted. With `project_id`: maximum LLM slots for that project. Without
  `project_id` (dashboard PARALLEL GENS chip): pool-wide active-generation
  target across all projects; lowering it drains gracefully (running
  generations finish, no new starts while active > target, then fair
  level-fill resumes) and persists in `engine_pool.json`.
- `POST /api/engine/workers` — runtime worker control:
  `{"project_id", "count", "max_workers"?, "reserve_workers"?}` — `count`
  resizes the SHARED pool (adds idle workers, or removes workers — a busy
  worker's in-flight job is finished or
  re-queued, never lost); `STATUS` shows the current count
- `POST /api/active/custom_code`, `POST /api/queue/custom_code` —
  inject code as a generation
- `GET /api/iterations?project_id=` — generation history
- `GET /api/llm/status`, `GET /api/llm/live` — pool-wide sessions/stats
- `POST /api/servers/add|remove|active|health|label`,
  `POST /api/servers/modelcheck/{sid}` (streaming-path self-check),
  `GET/POST /api/servers/budget/{sid}` (usage-budget status / config),
  `GET/PUT /api/config` — server registry + config
- `POST /api/projects/{pid}/agent/start`, `GET /api/agent/status`,
  `POST /api/agent/cancel` — the project agent
- `POST /api/snapshots`, `GET /api/snapshots`,
  `POST /api/snapshots/restore` — snapshot store
- `POST /kai` — the KAI protocol (text in, text out)
- `GET /api/system`, `GET /api/guardrails`, `GET/POST /api/autofix` —
  health and safety surfaces
- `GET /api/toolchains` — per-language compiler/interpreter availability
  on THIS OS (compiled + interpreted, with install hints per platform).
  KAI: `TOOLCHAINS`; GUI → Settings → **Toolchains** tab.

**Preferred interface for agents: KAI (§10).** It is designed for LLM
clients: tolerant parsing, compact OK/ERR replies, session state, and
per-project scoping. Use the raw HTTP API only when you need something
KAI does not expose.

---

## 21. Tests & development

```bash
pip install pytest
python -m pytest tests/
```

440+ tests, no network, temp dirs only: HTTP API + engine pool scoping,
suggest gates, every deterministic autofix rule, KAI grammar, tier
routing, cap-fill allocation, LLM repair flow. The suite is hermetic —
it passes with no dashboard running.

---

## 22. Performance notes (honest framing)

KAISEN has evolved real kernels autonomously (llama.cpp experiments): an
AVX2 SiLU 1.6× faster than llama.cpp's own AVX2 implementation
(0.242 vs 0.389 ms, max relative error 0.19%, dense-sweep verified),
and an AVX2 GELU ~74× faster than the naive scalar path (max error
2.1% — above the 1% goal, disclosed rather than hidden).

The end-to-end effect on gpt-oss-20b Q8_K inference was zero: decode and
prompt processing are ~90% Q8_K GEMM, and activation kernels are
single-digit percent of the trace. The lesson: **the harness defines the
win**. If the metric you score is not the metric you care about, the
champion will be optimized for the wrong thing. Judge results by
measurement of the real workload, not by headline multipliers.

---

*Manual is the complete reference as of KAISEN 0.1.10-alpha.*
