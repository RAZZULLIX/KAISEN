# KAI — the LLM-facing protocol (spec)

KAI is KAISEN's tool surface for LLM agents. It is **not** MCP: it is a
line-oriented, stateful, session-scoped protocol designed for small local
models. Two transports, same grammar:

- **stdio**: `python3 main.py --kai` (one session per process)
- **HTTP**: `POST /kai` with the command text as the request body and the
  reply as `text/plain` (one session per request)

When the dashboard has a server password set (`server.api_key` /
`KAISEN_API_KEY`), HTTP clients must send
`Authorization: Bearer <key>`; the stdio transport reads
`KAISEN_API_KEY` from the environment and forwards it automatically.

## Reliability contract

Every reply starts with `OK` or `ERR`. An error never kills the session
and always names what went wrong and what to do next. Input parsing is
deliberately tolerant, because LLMs decorate everything:

- `OK STATUS`, `OK? RUN`, `ERR STATUS`, `CMD: STATUS`, `command=STATUS`,
  `"STATUS"`, `` `STATUS` ``, `*STATUS*` all parse as their bare command.
- Commands are case-insensitive and accept common synonyms (alias table
  below). Unknown commands return `ERR unknown command — HELP for the
  reference`, never a traceback.
- Engine operations are scoped by project id; replies report the engine
  they acted on.

## Session state

- `PROJECT <id>` sets the session's project (persists across requests via the
  `kaisen_kai_sid` cookie — curl `-c/-b` keeps it; a plain curl without a
  cookie starts fresh, so send `PROJECT <id>` + the command in ONE body).
- Baseline code staged with `BASELINE` and the last `GOAL` result are
  session state used by the following commands.
- A `RUN` creates an in-flight goal; `WAIT`/`STATUS` report against that
  goal's engine even when other pool engines are also running.  Run goals are
  persisted to disk (`kai_runs.json`), so a daemon restart does not lose the
  budget.
- `PAUSE`/`RESUME`/`STOP`/`SMOKE` accept `ON <pid>` to target another pool
  member without re-selecting it.


## Commands

| Command | Effect |
|---|---|
| `PROJECT <id>` | select the session project (must exist) |
| `STATUS` | engine + pool overview, per-project; includes `LLM PIPELINES x running (z/y slots in flight)` — x = generations currently in flight (auto-sized pipelines share all available slots), z/y = requests in flight across the servers (server-wide, so it counts non-KAISEN traffic too) |
| `SPEC [id]` | the project's spec: steps, metrics, the prompt goal, and the SUCCESS goal (`SUCCESS <metric> <op> <value> THEN <actions> [MET gen N]` — the criterion that ends the project) |
| `RUN [<n>] [FOR <secs>] [WITH <k>] [ON <pid>]` | start evolution (forever by default), background. `<n>` = stop after n SCORED generations; `FOR <secs>` = time budget (paused time excluded — only burns while the engine runs); both = whichever comes first. Without `WITH`, AUTO generation sizing shares all available LLM slots evenly across running projects |
| `RUN ALL [FOR <secs>] [WITH <k>]` | start every pool member at once — same budget; without `WITH`, all projects share all available LLM slots evenly; with `WITH <k>`, each gets `k` pipelines |
| `BUDGET` | the in-flight run's budget: scored so far vs target + time remaining |
| `WORKERS <n> [ON <pid>]` | resize the SHARED worker pool (the same knob as the dashboard's worker chip); the size is REMEMBERED across restarts. Workers are shared across every project; per-project `max_workers`/`reserve_workers` are opt-in pins only. With no `<n>`: report the size + this project's job limits |
| `SUCCESS [<metric> <op> <value> [THEN a,b]]`, `MESSAGE [<text>]`, `ATTACH <names>`, `CLEAR`, `OFF` | the project's SUCCESS goal: show it (criterion, actions, message, attachments, `MET gen N on <date>`), set the criterion/actions, write the custom Telegram message (multi-line via `MESSAGE` + lines + `END`), choose attachments (`champion`, `llm_output`, `prompt`), clear the message/attachments, or remove the goal |
| `TELEGRAM [STATUS\|LOAD\|CHECK]` | the Telegram channel: whether the token/chat are set and where from; `LOAD` imports `KAISEN_TG_TOKEN` and `KAISEN_TG_CHAT_ID` into `secrets.json`; `CHECK` verifies the token with `getMe`.  Typing the token or the chat id through KAI is refused on purpose — a secret must not land in a session log |
| `BUDGET SERVER [<sid>] [SET max_tokens <n> reset <r> [max_generations <n>]]` | per-server usage budget (optional): caps tokens/generations inside a reset window; an exhausted server drops out of routing until it rolls over. `n` = `1000000` / `1M` / `2.5M`; `r` = `30s` / `5m` / `12h` / `3d` / `1w` / `12:00:00` (= 12h). Blank clears a limit |
| `SCORE <path> [ON <pid>]` | score any file through the project's pipeline — no engine, no run (audit copy under `runs/score_*`) |
| `FUZZY <n> [ON <pid>]` | opt-in prompt diversity: random top-N scored basis per generation; also feeds the prompt the last 10 scored outcomes. 0 = off (default). Runtime only |
| `WAIT [<secs>]` | block until the in-flight run finishes (or snapshot) |
| `PAUSE` / `RESUME` / `STOP [ON <pid>]` | engine controls |
| `BEST [id]` | champion source + metrics — resolves real and temp projects (via `/api/projects/{pid}/best`) |
| `GEN <n> [ON <pid>] [RAW\|CODE\|PROMPT\|DIFF]` | the full per-generation log: prompt sent, RAW LLM reply (reasoning included, un-truncated), extracted program, diff vs champion — reads the persistent `runs/gen_NNNN/` archive (one field arg returns just that part) |
| `SMOKE [pid]` (also `ON <pid>`) | run the pipeline once on the baseline |
| `SERVERS` | LLM servers with tier/smartness/cost/free slots |
| `SETS [<pid>]`, `SETS ADD <sid> <pid>...`, `SETS REMOVE <sid> <pid>...`, `SETS SET <pid> <sid>[,<sid>...]\|none` | list sets or a project's memberships; add/remove projects or atomically replace one project's set memberships on the fly. Joining a running active workspace starts the project; leaving it stops the engine |
| `HASHTAGS [<pid>]`, `HASHTAGS SET <pid> <tag>[,<tag>...]\|none` | list or change opt-in sharing hashtags (`#` optional). Same hashtag + same code identity shares one group-wide generation number; semantic-equal code is one generation; valid/constraint candidates are re-evaluated under each project's own goal/constraints, build/verify/score failures are inherited without re-running; joining shows transient `JOINING` only during the dedupe/backfill pass |
| `MODELS [skill]` | per-(model, skill) scoreboard: attempts, one-shots, wins, $ — which model does what best |
| `TOOLCHAINS` | per-language toolchain/compiler status |
| `ESTIMATE <in> [<out>]` | per-server cost/time estimate for a call of that size |
| `MODELCHECK [<sid>]` | verify a server's STREAMING path (first-token latency, content reaches the stream, prefill tps) |
| `LOGS [pid] [lines <n>] [grep <text>]` | engine log lines with filters |
| `BASELINE [lang]` + code lines + `END` | stage the starting program |
| `CANDIDATE [lang]` + code lines + `END` | queue code as a generation |
| `SNAPSHOT [LIST\|TAKE\|RESTORE <id>]` | config/project snapshots |
| `GOAL <words> [TEMP]` | build a new project from a goal (suggest loop). TEMP: lives under the `temp/` root, wiped at server close/next startup |
| `ACCEPT <id>` | keep the project built by the last GOAL (carries its TEMP flag) |
| `CREATE <id> [TEMP] <spec-json>` | create a project from an explicit spec; TEMP = temp-rooted |
| `FACTORY [ALGOS a,b] [LANGS c,python,rust,go] [CASES n] [BUILD_TIMEOUT sec] [CASE_TIMEOUT sec] [FORCE]` | generate algorithm × language projects (each self-checked: baseline builds, passes its seeded fuzz gate vs reference, scores) and register them; existing ids are skipped unless `FORCE` (delete + recreate) |
| `AUTOFIX [tries <n>] [repair <n\|off>] [candidates <n>]` | per-run compile-loop caps for the session project: deterministic autofix turns (default 5), LLM repair attempts (default 3; `off` = deterministic only, then fail), candidate fallback blocks (default 3) |
| `HELP` | this reference |

## Grammar notes

- `RUN 20` = stop after 20 scored generations. `RUN FOR 600` = 10-minute
  budget. `RUN WITH 3` = three parallel LLM pipelines. Flags combine in
  any order; `ON <pid>` targets another pool member.
- **Sizing is remembered.** `RUN WITH <k>` and `WORKERS <n>` are runtime
  knobs that persist (`engine_pool.json`): the next boot restores what you
  set instead of reverting to the project's STARTUP defaults, so KAI and
  the dashboard always agree. `SPEC` and `STATUS` report the live values;
  the project spec's `engine.workers` / `engine.parallel_gens` remain the
  startup defaults they fall back to for a project that never ran.

### Shared pools and standard scheduling

- **LLM slots are shared; generations are not queued.** Every running
  project competes for the same process-wide slots. `engine.parallel_gens: k`
  (KAI `RUN WITH k`, API `POST /api/engine/parallel_gens`) is the maximum
  number of slots that project may hold at once — **not** a number of
  generation requests to pre-queue. There is **no generation queue**: a
  producer waiting for capacity is only a slot waiter (no generation
  number, prompt, session, or directory exists yet). The moment a slot is
  granted, KAISEN reads the **current champion**, builds the prompt, and
  starts that generation immediately. If a worker finds a new best while a
  producer is waiting, the next generation starts from that new best
  instead of a stale queued prompt.
- **Pool-wide PARALLEL GENS target (dashboard chip).** Calling
  `POST /api/engine/parallel_gens` without `project_id` sets the maximum
  number of **active generations across all projects** (and applies the
  same per-project cap to every active engine). Lowering it is graceful:
  already-running generations continue to completion; **no new generation
  starts while total active > target**. Once active drains to the target,
  normal fair level-fill resumes with `min(configured server slots, target)`
  as the slot budget (1 per waiting project, then 2, 3, ...). The target is
  persisted in `engine_pool.json` and restored before engines start.
- Standard projects share all configured slots **level by level**: every
  waiting project gets 1 slot, then every project gets a 2nd, then a 3rd,
  and so on, until the pool is saturated (13 slots across 8 projects =
  2×5 + 1×3). A project busy on shared worker candidates or with no
  waiting pipeline does not hold a share empty; after a short startup
  grace, free slots cascade to the remaining waiting projects.
  `engine.parallel_gens: 0` (AUTO) uses the same fair slot scheduling;
  `engine.max_parallel` stays an opt-in extra spend cap, and `reserve`
  optionally holds endpoints across generations.
- **Pending evaluations survive crashes and restarts.** Every submitted
  worker job is journaled to `projects/<id>/pending_jobs.json` before it
  enters the pool and removed only after its result is applied. On a server
  crash/restart the engine re-submits all journaled jobs that still have no
  result row, and also recovers untested `runs/gen_*/candidate.*`
  directories left by an older process. Recovery runs on a background
  thread so a deep backlog never blocks startup; existing results are never
  re-run twice. An explicit **Stop** cancels in-flight jobs and clears
  their journal entries.
- **Workers are a shared pool too.** One worker pool serves every project;
  jobs rotate between projects and no worker belongs to a project. The
  `engine.workers` field only asks the shared pool to be at least that big
  (the pool never allocates N×workers). Per-project `engine.max_workers`
  and `engine.reserve_workers` are **opt-in pins/caps** only; standard
  projects leave them unset (0/null) so all workers stay available to all
  projects.
- Multi-line commands (`BASELINE`, `CANDIDATE`) end with a line that is
  exactly `END`.
- `FACTORY`
  blocks while it generates + self-checks every project (a full 40-project
  run takes a few minutes).

## Success goals vs run budgets

Two different things end a run, and a client must not confuse them:

- **Run budget** (`RUN <n>`, `RUN FOR <secs>`) — a LIMIT you set with the
  command. `BUDGET` counts against it, `WAIT` blocks on it, it is persisted
  in `kai_runs.json` so a daemon restart keeps the remaining budget, and it
  is cleared when the run ends. Reaching it ends *the run*.
- **Success goal** — the project's own criterion, declared once in
  `project.json`: `"goal": {"when": {"metric": …, "op": …, "value": …},
  "then": [...]}`, with `then` defaulting to `["stop", "ping"]` (manual §5).

When the project's CHAMPION satisfies that goal the engine acts by itself,
with no command in flight: it appends a `goal_met` row to the project
history, pings (Telegram when configured), and by default **stops the
project**. The latch lives in the project's `state.json`, so a restart
neither resumes a finished project nor re-pings it; **editing the goal
re-arms it**. `SPEC` shows the criterion and whether it already fired:

```
SUCCESS proved_open >= 2 THEN stop, ping [MET gen 147 @ 2026-09-17 17:08]
```

The `MET` bracket carries the generation that reached the goal and the date
it happened (`met_at` in the API payload, also shown in the GUI's Goal
column, which the projects list can filter and sort on).

A goal can also push a **custom Telegram message** — written in the spec with
`{variables}` (`{project}`, `{goal}`, `{seen}`, `{generation}`, `{datetime}`,
`{fitness}`, `{metrics}`, `{detail}`, …) and optionally the winning file, the
LLM reply and the prompt as attachments (`then: ["telegram"]`, manual §5).

So a run can end because its budget ran out *or* because the project is
done. `STATUS`/`BUDGET` describe the budget; a project stopped by its goal
is the project saying it has nothing left to reach — check `SPEC`, and
edit the goal if you want it to keep going.

## Success goals and Telegram, from KAI

Arm a project's goal — and its notification — without editing JSON, and
without a secret ever appearing in the transcript:

```
TELEGRAM                       # token set? from where? chat id? ready?
TELEGRAM LOAD                  # KAISEN_TG_TOKEN (env) → secrets.json (0600)
TELEGRAM CHECK                 # OK telegram token works — @your_bot

PROJECT erdos-10
SUCCESS                        # show the goal, message, attachments, MET …
SUCCESS proved_open >= 2 THEN telegram,stop
SUCCESS MESSAGE
🎯 {project} hit {goal} at gen {generation} ({datetime})
{detail}
champion {fitness} · {metrics}
END
SUCCESS ATTACH champion,llm_output,prompt
```

* Bare `SUCCESS` prints the criterion, the actions, the message, the
  attachments and — if it already fired — `MET gen N on <date>`.
* Editing the success goal (criterion/actions) re-arms a goal that already
  fired; bare `SUCCESS` shows `MET gen N on <date>` for the current latch.
* `SUCCESS MESSAGE <text>` sets a one-line message; `SUCCESS MESSAGE` alone
  reads lines until `END` (the block never swallows the commands after it).
* `SUCCESS THEN stop,ping` changes only the actions; `SUCCESS ATTACH none`
  clears attachments; `SUCCESS CLEAR` drops message + attachments;
  `SUCCESS OFF` removes the goal entirely.
* Every command is validated server-side against the project's own metrics
  and the variable/attachment registries, so a typo comes back as
  `ERR … unknown variable {nope}` — never as a message with a blank spot.

**The token and the chat id are never typed through KAI.**  `TELEGRAM
TOKEN …` and `TELEGRAM CHAT …` are refused on purpose (they would land in the
session log); put them in `KAISEN_TG_TOKEN` / `KAISEN_TG_CHAT_ID` and run
`TELEGRAM LOAD`, or paste them in Settings → Telegram, whose **Check** button
does the same `getMe`.

## Routing

Servers carry tier (`tiny`/`small`/`large`), priority, smartness,
context window and $/Mtoken cost. Requests route **cost-first**: the
lowest tier that can do the job, then priority, then free capacity; busy
servers fall through so the pipeline never stalls. `ESTIMATE` shows the
math before you commit.
