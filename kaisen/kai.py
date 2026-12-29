#!/usr/bin/env python3
# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
# Licensed under the MIT License; see LICENSE.
"""KAISEN Agent Protocol (KAI) — the LLM-facing API of the framework.

Deliberately NOT MCP. MCP makes models do protocol gymnastics (JSON-RPC
handshakes, schema round-trips, content arrays) before any work happens.
KAI is a line-oriented, stateful, tolerant protocol: an LLM connects,
sets a project once, and drives evolution with one-word commands.
Responses are compact text blocks that small models can re-feed into
their next turn without summarization loss.

Grammar (case-insensitive, trailing punctuation ignored):

    PROJECT <id>             set session project
    STATUS                   engine + project status (lists all active projects)
    SPEC                     pipeline/metrics/goal summary
    RUN [<n>] [FOR <secs>] [ON <pid>] [WITH <k>]
                             start evolving in the background — forever by
                             default; <n> / FOR <secs> are optional goals;
                             WITH <k> drives k LLM pipelines in parallel
    WAIT [<secs>]            block until the in-flight run finishes
    PAUSE | RESUME | STOP    engine control
    BEST                     champion source code + metrics
    SMOKE                    run the pipeline once on the baseline
    BASELINE [lang]          stage starting code; lines until END
    CANDIDATE [lang]         queue YOUR code; lines until END
    SNAPSHOT [LIST|TAKE|RESTORE <id>] [ON <pid>]
    SERVERS                  LLM servers + active set
    GOAL <words...>          AI designs + smoke-validates a whole project
                             (blocking, minutes on small models); uses the
                             staged BASELINE; returns the spec JSON
    ACCEPT <id>              create the project from the last GOAL spec
    CREATE <id> <spec-json>  create a project from a hand-written spec
    HELP                     this reference
    QUIT                     end session

Transports:
- stdio : python main.py --kai        (spawns the dashboard if needed)
- HTTP  : POST /kai on the dashboard (text/plain in, text/plain out)
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .util import fmt_num, load_json, save_json
from . import goals as goals_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
_RUNS_FILE = REPO_ROOT / "kai_runs.json"   # persistent run goals (gitignored)


# ---------------------------------------------------------------------------
# dashboard client (same-machine HTTP + project file access)
# ---------------------------------------------------------------------------


class KaiError(Exception):
    pass


class KaiClient:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        # One persistent session: cookies (including the KAI sticky-project
        # session cookie) survive across requests, so a CLI client keeps its
        # selected project between calls — just like curl -c/-b would.
        self._session = requests.Session()
        # The dashboard may require a server password. The client reads
        # the same env var the server does (KAISEN_API_KEY) — set it
        # here and both sides agree; empty = no auth.
        key = os.environ.get("KAISEN_API_KEY", "").strip()
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
             read_timeout: float = 120.0) -> Dict[str, Any]:
        url = self.base + path
        try:
            if method == "GET":
                resp = self._session.get(url, headers=self.headers, timeout=(3.0, read_timeout))
            elif method == "POST":
                resp = self._session.post(url, json=body, headers=self.headers,
                                          timeout=(3.0, read_timeout))
            elif method == "PUT":
                resp = self._session.put(url, json=body, headers=self.headers,
                                         timeout=(3.0, read_timeout))
            else:
                raise KaiError(f"unsupported method {method}")
        except requests.exceptions.ConnectionError as e:
            raise KaiError(f"dashboard unreachable at {self.base}: {e}") from e
        except requests.exceptions.Timeout as e:
            raise KaiError(f"dashboard timed out ({path}): {e}") from e
        try:
            data = resp.json()
        except ValueError:
            data = {"ok": False, "error": f"non-JSON response ({resp.status_code})"}
        if resp.status_code >= 400 and "error" not in data:
            data["error"] = f"HTTP {resp.status_code}"
        return data

    def download(self, path: str) -> Tuple[bytes, str]:
        """GET a binary endpoint (export).  Returns (bytes, filename) —
        the filename comes from Content-Disposition when present."""
        url = self.base + path
        try:
            resp = self._session.get(url, headers=self.headers, timeout=(3.0, 300.0))
        except requests.exceptions.RequestException as e:
            raise KaiError(f"dashboard unreachable at {url}: {e}") from e
        if resp.status_code >= 400:
            try:
                err = resp.json().get("error", f"HTTP {resp.status_code}")
            except ValueError:
                err = f"HTTP {resp.status_code}"
            raise KaiError(str(err))
        import re as _re
        m = _re.search(r'filename="?([^";]+)', resp.headers.get("Content-Disposition", ""))
        return resp.content, (m.group(1) if m else "")

    def upload(self, path: str, data: bytes) -> Dict[str, Any]:
        """POST raw bytes (import).  Same JSON-reply contract as call()."""
        url = self.base + path
        headers = dict(self.headers)
        headers["Content-Type"] = "application/zip"
        try:
            resp = self._session.post(url, data=data, headers=headers,
                                      timeout=(3.0, 300.0))
        except requests.exceptions.RequestException as e:
            raise KaiError(f"dashboard unreachable at {url}: {e}") from e
        try:
            out = resp.json()
        except ValueError:
            out = {"ok": False, "error": f"non-JSON response ({resp.status_code})"}
        if resp.status_code >= 400 and "error" not in out:
            out["error"] = f"HTTP {resp.status_code}"
        return out


    def alive(self) -> bool:
        try:
            self.call("GET", "/api/projects", read_timeout=3.0)
            return True
        except KaiError:
            return False


def _spawn_dashboard(host: str, port: int) -> None:
    log_path = Path(os.environ.get("KAISEN_KAI_LOG", str(REPO_ROOT / "kai-dashboard.log")))
    with open(log_path, "a", encoding="utf-8") as log:
        subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "main.py"), "--host", host, "--port", str(port)],
            cwd=str(REPO_ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def connect(host: str, port: int, auto_start: bool = True, wait_s: float = 60.0) -> KaiClient:
    client = KaiClient(f"http://{host}:{port}")
    if client.alive():
        return client
    if not auto_start:
        raise KaiError(
            f"dashboard not running at http://{host}:{port} and auto-start is disabled "
            "(KAISEN_KAI_NO_AUTOSTART=1). Start it with: python main.py"
        )
    _spawn_dashboard(host, port)
    deadline = time.time() + wait_s
    while time.time() < deadline:
        time.sleep(1.0)
        if client.alive():
            return client
    raise KaiError(f"dashboard did not become ready at http://{host}:{port} within {wait_s:.0f}s")


# ---------------------------------------------------------------------------
# the protocol
# ---------------------------------------------------------------------------

HELP_TEXT = """KAI protocol — the SERVER's replies start with OK or ERR; you send
BARE command lines, never prefixed with OK. Commands (case-insensitive):
  PROJECT <id>                set session project (STICKY for this session)
  STATUS                      engine + project status (lists all active projects)
  SPEC                        pipeline steps, metrics, goal
  RUN [<n>] [FOR <secs>] [ON <pid>] [WITH <k>]
                             start evolving NOW (background).
                             No goal = run FOREVER until STOP. <n> = stop
                             after n SCORED generations; FOR <secs> = time
                             budget (paused time excluded — only burns while
                             the engine runs); WITH <k> = k LLM pipelines.
                             Both given? The run ends at whichever comes first.
  RUN ALL [FOR <secs>] [WITH <k>]
                             start every pool member at once, same budget and
                             pipeline count each — optional: everything about
                             multi-engine mode is opt-in
  BUDGET                      in-flight run's budget: scored so far + time left
  WORKERS <n> [ON <pid>]      resize the SHARED worker pool to n processes
                             (same knob as the dashboard's worker chip) and
                             REMEMBER it: the size survives a restart, so
                             KAI and the GUI always agree. Without <n> it
                             reports the size + this project's job limits.
                             Workers are SHARED by every active project:
                             per-project max/reserve_workers are opt-in pins
                             only (standard projects leave them unset).
  SUCCESS [<metric> <op> <value> [THEN a,b]] | MESSAGE [<text>] | ATTACH <a,b> | CLEAR | OFF
                             the project's SUCCESS GOAL.  Bare SUCCESS shows
                             it (criterion, actions, message, attachments,
                             and MET gen N + date if it already fired).
                             `SUCCESS proved_open >= 2 THEN telegram,stop`
                             sets the criterion and actions.  MESSAGE with no
                             text starts a block ending with END (multi-line);
                             `MESSAGE <text>` sets one line.  ATTACH takes
                             champion, llm_output, prompt (or `none`).
                             CLEAR drops the message/attachments; OFF removes
                             the goal.  Variables: {project} {project_id}
                             {metric} {op} {value} {seen} {goal} {generation}
                             {date} {time} {datetime} {fitness} {metrics}
                             {detail} {actions}.  Validation is server-side:
                             a typo returns ERR, never a blank spot.
  TELEGRAM [STATUS|LOAD|CHECK]
                             the Telegram channel.  STATUS: token set, from
                             where, chat set, ready?  LOAD copies
                             KAISEN_TG_TOKEN and KAISEN_TG_CHAT_ID from the
                             environment into secrets.json (0600, gitignored).
                             CHECK asks Telegram whether the token works.
                             The token and the chat id are NEVER typed through
                             KAI — they would land in the transcript.
  BUDGET SERVER [<sid>] [SET max_tokens <n> reset <r> max_generations <n>]
                             per-server usage budget (optional). Caps tokens /
                             generations inside a reset window so a frontier
                             model cannot burn its allowance; an exhausted
                             server drops out of routing until it rolls over.
                             n = 1000000 | 1M | 1,000,000 | 2.5M; r = 30s | 5m
                             | 12h | 3d | 1w | 12:00:00 (= 12h). Blank clears.
  SCORE <path> [ON <pid>]     score any file through build+verify+score —
                             no engine, no run, no ceremony (audit in runs/)
  FUZZY <n> [ON <pid>]        opt-in diversity: seed each prompt with a random
                             one of the top N scored iterations instead of the
                             champion (0 = off; also feeds the mule its own
                             recent outcomes). Resets on engine restart.
  ESTIMATE <in> [<out>]      per-server cost/time for a call of that size
  WAIT [<secs>]               block until the in-flight run finishes
  PAUSE | RESUME | STOP [ON <pid>]
                             engine control — ON <pid> targets another pool
                             member without re-selecting it
  BEST                        champion source code
  GEN <n> [ON <pid>] [RAW|CODE|PROMPT|DIFF]
                             the FULL per-generation log: the prompt sent
                             to the LLM, its RAW reply (reasoning included,
                             un-truncated), the EXTRACTED program, and the
                             diff vs the champion/baseline.  The live
                             GENERATIONS window scrolls too fast — GEN reads
                             the persistent archive (runs/gen_NNNN/). One
                             field arg returns just that part.
  SMOKE [pid] | SMOKE ON <pid>
                             run pipeline once on the baseline
  BASELINE [lang]             stage starting code: lines until END
  CANDIDATE [lang]            queue code into evolution: lines until END
  SNAPSHOT [LIST|TAKE|RESTORE <id>] [ON <pid>]
  SERVERS                     LLM servers + active set
  SETS [<pid>]                list sets (active, members, running), or one
                              project's memberships
  SETS ADD <sid> <pid> [...]  add project(s) to a set; if it is the active
                              running workspace, their engines start now
  SETS REMOVE <sid> <pid> [...] remove project(s) from a set; leaving the
                              active workspace stops their engine
  SETS SET <pid> <sid>[,<sid>...] | SETS SET <pid> none
                              atomically replace a project's set membership
  HASHTAGS [<pid>]            list project sharing hashtags, or one project's
  HASHTAGS SET <pid> <tag>[,<tag>...] | HASHTAGS SET <pid> none
                              set sharing hashtags (same hashtag + same code
                              -> projects share generated candidates; each
                              project still evaluates them under its own
                              goal/constraints)
  LOGS [pid] [lines <n>] [grep <text>]
                             recent engine log lines (default 100). grep is a
                             case-insensitive substring; bare word = project id
  MODELCHECK [<sid>]         verify a server's STREAMING path (what a generation
                             + the GUI live view use): first-token latency,
                             whether content reaches the stream, prefill tps.
                             Catches "generates in the model log but the KAISEN
                             chat stays empty" without hunting through log files
  TOOLCHAINS                  per-language toolchain availability on this OS
  GOAL <words...> [TEMP]     AI designs + validates a project (blocking);
                             uses the staged BASELINE as the program.
                             TEMP: the project lands in the temp/ root and
                             everything it writes is wiped at server close
                             or next startup — a quick run leaves no trace
                             and the real setup is NEVER touched.

  ACCEPT <id>                 create the project from the last GOAL spec
  CREATE <id> [TEMP] <spec-json>
                             create a project from a hand-written spec
                             (TEMP: lives in temp/, wiped on close/restart)
  EXPORT <id> [to <path>]   download a project as a portable .kaisen.zip
  EXPORT SET <sid> [to <path>]
                            a SET + all its projects in one .kaisen.zip
                            (default path: exports/ in the KAISEN folder)
  IMPORT <path>             import a .kaisen.zip — project or set, the kind
                            is auto-detected.  Nothing is ever overwritten:
                            colliding ids are renamed -2, -3, … and every
                            old → new mapping is reported.
  AUTOFIX [tries <n>] [repair <n|off>] [candidates <n>]
                             compile-loop knobs for the session project:
                             deterministic autofix turns (default 5), LLM
                             repair attempts (default 3; off = 0), and how
                             many candidate code blocks from one reply to try
                             latest-first when a build fails (default 3)
  HELP                        this text
  QUIT                        end session
NOTES: HTTP clients are FRESH per request — send PROJECT <id> + the command
in ONE body, or pass a cookie (curl -c/-b) so the server remembers the
project. Run budgets survive daemon restarts (kai_runs.json).
PROJECT/RUN are scoped to the ACTIVE SET workspace: a project outside it
cannot be switched to (the dashboard's Sets feature, docs/SETS.md);
projects you CREATE while a set is active join that set automatically.
Examples:
  PROJECT md5-speed
  RUN
  WAIT 300
  BASELINE c
  int main(){return 0;}
  END
  GOAL make it as fast as possible, output must stay identical
  ACCEPT md5-speed-2
  RUN 50
  BEST"""


# command word -> aliases. First word of the line is matched (case-insensitive,
# trailing punctuation stripped). Several aliases per command so small models
# that paraphrase the verb still get through.
ALIASES: Dict[str, List[str]] = {
    "PROJECT": ["PROJECT", "USE", "SET", "PICK"],
    "STATUS": ["STATUS", "STATE", "ST"],
    "SPEC": ["SPEC", "DESCRIBE", "SHOW", "INSPECT", "INFO"],
    "RUN": ["RUN", "ITERATE", "EVOLVE", "OPTIMIZE", "GO"],
    "SCORE": ["SCORE", "EVAL", "TESTFILE"],
    "FUZZY": ["FUZZY", "VARY", "DIVERSE"],
    "PAUSE": ["PAUSE", "HALT", "FREEZE"],
    "WAIT": ["WAIT", "SYNC", "AWAIT", "JOIN"],
    "BUDGET": ["BUDGET", "TIME", "REMAINING", "LEFT"],
    "WORKERS": ["WORKERS", "WORKER", "PROCS"],
    "TELEGRAM": ["TELEGRAM", "TG"],
    "SUCCESS": ["SUCCESS", "GOALMSG", "GOALTEXT"],
    "LOGS": ["LOGS", "LOG", "TAIL"],
    "MODELCHECK": ["MODELCHECK", "CHECKMODEL", "MCHECK"],
    "SERVERS": ["SERVERS", "LLM", "BACKENDS"],
    "SETS": ["SETS", "WORKSPACES", "WORKSPACE", "MEMBERSHIP", "MEMBERS"],
    "HASHTAGS": ["HASHTAGS", "HASHTAG"],
    "MODELS": ["MODELS", "SCOREBOARD", "RANKINGS"],
    "TOOLCHAINS": ["TOOLCHAINS", "TOOLS", "COMPILERS", "LANGTOOLS"],
    "AUTOFIX": ["AUTOFIX", "FIXER"],
    "RESUME": ["RESUME", "UNPAUSE", "CONTINUE", "PLAY"],
    "STOP": ["STOP", "KILL", "OFF"],
    "BEST": ["BEST", "CHAMPION", "CHAMP", "WINNER"],
    "GEN": ["GEN", "GENERATION", "SHOWGEN"],
    "SMOKE": ["SMOKE", "TEST", "CHECK"],
    "CANDIDATE": ["CANDIDATE", "SUBMIT", "INJECT", "CODE", "PATCH"],
    "SNAPSHOT": ["SNAPSHOT", "SNAP", "SAVE", "RESTORE", "ROLLBACK", "UNDO"],
    "GOAL": ["GOAL", "SUGGEST", "DESIGN", "BUILD", "NEW"],
    "CREATE": ["CREATE", "MAKE"],
    "FACTORY": ["FACTORY", "FABRICATE", "GENPROJECTS"],
    "ESTIMATE": ["ESTIMATE", "COST", "PRICE", "BUDGET"],
    "ACCEPT": ["ACCEPT", "ADOPT"],
    "EXPORT": ["EXPORT", "PACK", "ZIP", "SHARE"],
    "IMPORT": ["IMPORT", "UNPACK", "LOAD"],
    "HELP": ["HELP", "H", "?"],
    "QUIT": ["QUIT", "EXIT", "BYE", "DONE", "END-SESSION"],
}

# First-wins: an alias that collides with a REAL command name never shadows
# it.  (ESTIMATE lists "BUDGET" as a synonym; BUDGET is also its own command.
# Without this the later dict entry overwrote the real BUDGET, so `BUDGET`
# silently became ESTIMATE — the per-server budget was unreachable via the
# command that is named after it.)
_ALIAS_INDEX: Dict[str, str] = {}
for _cmd, _ws in ALIASES.items():
    for _w in _ws:
        _k = _w.lower()
        if _k not in _ALIAS_INDEX:
            _ALIAS_INDEX[_k] = _cmd


def _split(line: str) -> Tuple[str, str]:
    line = line.strip()
    # Small models decorate their output: strip quotes/backticks/markdown,
    # command labels, and the server-side OK/ERR convention they imitate.
    line = line.strip('"\'`*').strip()
    line = re.sub(r"^(command|cmd)\s*[:=]?\s*", "", line, flags=re.I)
    line = re.sub(r"^ok\??[\s:,\/]*", "", line, flags=re.I)
    line = re.sub(r"^err(or)?[\s:,\/]*", "", line, flags=re.I)
    word, _, rest = line.partition(" ")
    word = re.sub(r"[:.,;!?]+$", "", word.strip()).lower()
    return word, rest.strip()


class KaiSession:
    """One LLM session: project context + backend client."""

    def __init__(self, client: KaiClient):
        self.client = client
        self.project: Optional[str] = None
        # Sidecar state: baseline code staged for GOAL, last suggested spec,
        # and the in-flight run goal (None targets = run forever).  The run
        # goal persists to disk so a daemon restart doesn't lose the budget.
        # A session carries EITHER one single-project goal (RUN) or a list of
        # them (RUN ALL) — never both.
        self._baseline_code: Optional[str] = None
        self._baseline_lang: Optional[str] = None
        self._last_spec: Optional[Dict[str, Any]] = None
        self._last_temp: bool = False
        self._run_goal: Optional[Dict[str, Any]] = None
        self._run_goals: List[Dict[str, Any]] = []
        loaded = self._load_run_state()
        if isinstance(loaded, list):
            self._run_goals = loaded
        elif isinstance(loaded, dict):
            self._run_goal = loaded

    def _load_run_state(self):
        """Persisted run goals: either a single dict (RUN) or a list (RUN ALL)."""
        data = load_json(_RUNS_FILE, None)
        if isinstance(data, dict):
            goals = data.get("goals")
            if isinstance(goals, list) and goals:
                return goals
            if data.get("pid"):
                return data
        return None

    def _save_run_state(self) -> None:
        if self._run_goals:
            save_json(_RUNS_FILE, {"goals": self._run_goals})
        elif self._run_goal:
            save_json(_RUNS_FILE, self._run_goal)
        else:
            try:
                _RUNS_FILE.unlink(missing_ok=True)
            except Exception:
                pass

    def _load_run_goal(self) -> Optional[Dict[str, Any]]:
        data = self._load_run_state()
        return data if isinstance(data, dict) else None

    def _save_run_goal(self) -> None:
        if self._run_goal:
            save_json(_RUNS_FILE, self._run_goal)
        else:
            try:
                _RUNS_FILE.unlink(missing_ok=True)
            except Exception:
                pass

    def _parse_on(self, arg: str) -> Optional[str]:
        """Extract `ON <pid>` from a command tail, or None.  Lets STOP/SMOKE/
        PAUSE/RESUME target another pool member without re-selecting it."""
        tokens = arg.split()
        for i, t in enumerate(tokens):
            if t.upper().rstrip(":,s") == "ON" and i + 1 < len(tokens):
                return tokens[i + 1].strip().lower()
        return None

    def _need_project(self) -> str:
        if not self.project:
            raise KaiError("no project set — use PROJECT <id> (see SERVERS/HELP)")
        return self.project

    def _active_state(self) -> Dict[str, Any]:
        try:
            return self.client.call("GET", "/api/active", read_timeout=10.0)
        except KaiError:
            return {"engine_state": "down", "state": {}}

    # -- commands ----------------------------------------------------------

    def cmd_project(self, arg: str) -> str:
        pid = arg.strip().lower()
        if not pid:
            raise KaiError("PROJECT needs an id — e.g. PROJECT md5-speed")
        out = self.client.call("GET", "/api/projects", read_timeout=10.0)
        ids = [p["id"] for p in out.get("projects", [])]
        if pid not in ids:
            raise KaiError(f"project '{pid}' not found — known: {', '.join(ids) or 'none'}")
        self.project = pid
        name = next(p["name"] for p in out["projects"] if p["id"] == pid)
        return f"OK project={pid} ({name})"

    def cmd_status(self, arg: str) -> str:
        act = self._active_state()
        st = act.get("state", {})
        lines = ["OK"]
        eng_pid = act.get("project_id")
        eng = act.get("engine_state", "down")
        entry = self._engine_entry(eng_pid) if eng_pid else None
        extras = []
        vr = (entry or {}).get("valid_rate") or {}
        if vr.get("valid_rate") is not None:
            extras.append(f"valid={vr['valid_rate'] * 100:.0f}%")
        af = (entry or {}).get("autofix") or {}
        if af:
            extras.append(f"autofix={af['max_tries']}/{af['repair_max']}")
        if (entry or {}).get("workers") is not None:
            extras.append(f"workers={entry['workers']}")
        if extras:
            extras = " (" + " ".join(extras) + ")"
        else:
            extras = ""
        lines.append(f"ENGINE {eng} gen={st.get('generation', '-')} paused={st.get('paused', '-')} project={eng_pid or '-'}{extras}")
        if (entry or {}).get("spec_revision"):
            lines[-1] += f" spec={entry['spec_revision']}"
        # Utilization: how much of the active LLM capacity the pool is using.
        # SERVERS shows per-server slots; this line sums it so a glance tells
        # you "you're running 3 of 12 possible pipelines" without doing math.
        # The two numbers are DIFFERENT units, so each is labelled: "active"
        # counts this pool's pipelines (RUNNING engines only — a paused engine
        # holds none), "slots in flight" counts requests across the servers,
        # which includes traffic that is not ours.  Unlabelled, a paused pool
        # reads as "0/12 (3 in flight)" — a contradiction.
        try:
            llm_status = self.client.call("GET", "/api/llm/status", read_timeout=10.0)
            servers = llm_status.get("servers") or []
            total = sum(max(1, int(s.get("max_concurrent", 1) or 1))
                        for s in servers if s.get("enabled", True) and s.get("online") is not False)
            inflight = sum(int(s.get("inflight", 0) or 0) for s in servers if s.get("enabled", True))
            llm_act = act.get("llm")
            if isinstance(llm_act, dict) and "live_generations" in llm_act:
                live = llm_act.get("live_generations") or {}
                active_pipelines = sum(int(v) for v in live.values()) if isinstance(live, dict) else 0
                lines.append(f"LLM PIPELINES {active_pipelines} running "
                             f"({inflight}/{total} slots in flight)")
            else:
                active_pipelines = sum(int(e.get("parallel_gens", 0) or 0)
                                       for e in (act.get("engines") or [])
                                       if e.get("engine_state") in ("running", "joining"))
                lines.append(f"LLM PIPELINES {active_pipelines}/{total} active "
                             f"({inflight}/{total} slots in flight)")
        except KaiError:
            pass
        best = st.get("best") or {}
        if best:
            lines.append(f"BEST fitness={fmt_num(best.get('fitness'))} metrics: " +
                         " ".join(f"{k}={fmt_num(v)}" for k, v in (best.get('metrics') or {}).items()))
        if self._run_goal:
            goal = self._run_goal
            prog = self._run_progress(goal, self._engine_entry(goal["pid"]))
            if goal["ts_deadline"]:
                prog += f", {max(0.0, goal['ts_deadline'] - time.time()):.0f}s left"
            lines.append("RUN " + prog + " (in flight — WAIT/BUDGET/STOP)")
        elif self._run_goals:
            lines.append(f"RUN ALL in flight: {len(self._run_goals)} projects")
        if self.project:
            spec = self.client.call("GET", f"/api/projects/{self.project}/spec", read_timeout=10.0).get("spec")
            if spec:
                lines.append(f"SESSION PROJECT {spec.get('id')} \"{spec.get('name')}\" ({spec.get('language')})")
        engines = act.get("engines")
        lines.append("ACTIVE PROJECTS")
        if engines:
            for e in engines:
                mark = "*" if e.get("project_id") == self.project else " "
                lines.append(f"  {mark}{e.get('project_id')} {e.get('engine_state')} gen={e.get('generation')} paused={e.get('paused')} best={fmt_num(e.get('best_fitness'))}")
        else:
            lines.append("  (none)")
        return "\n".join(lines)

    def cmd_spec(self, arg: str) -> str:
        pid = arg.strip() or self._need_project()
        spec = self.client.call("GET", f"/api/projects/{pid}/spec", read_timeout=10.0).get("spec")
        if not spec:
            raise KaiError(f"project '{pid}' not found")
        lines = [f"OK {spec.get('id')} \"{spec.get('name')}\" ({spec.get('language')}, artifact {spec.get('artifact_name')})"]
        goal = (spec.get("prompts") or {}).get("goal", "")
        if goal:
            lines.append(f"GOAL {goal[:200]}")
        # The SUCCESS goal (spec `goal.when`/`then`) is NOT the prompt goal
        # above: it is the criterion that ends the project.
        lines.extend(self._success_goal_lines(pid, spec))
        steps = spec.get("steps", {})
        for stage in ("build", "verify", "score"):
            s = steps.get(stage, [])
            if stage == "build":
                s = [s] if s else []
            for i, st in enumerate(s if isinstance(s, list) else [s]):
                if (st.get("inline") or {}).get("code"):
                    kind = f"inline {st['inline'].get('lang', 'python')}"
                else:
                    kind = st.get("program", "?")
                n = f"{stage}[{i}]" if stage != "build" else "build"
                lines.append(f"STEP {n} {kind} args={st.get('args')} timeout={st.get('timeout')}")
        metrics = spec.get("metrics", {})
        lines.append("METRICS " + (", ".join(
            f"{k}({v.get('direction', 'lower')},w={v.get('weight', 1)}"
            + (f",c={v.get('constraint')}" if v.get("constraint") is not None else "")
            + ")" for k, v in metrics.items()
        ) or "none"))
        return "\n".join(lines)

    def _success_goal_lines(self, pid: str, spec: Dict[str, Any]) -> List[str]:
        """The project's SUCCESS goal — the criterion that ends the project.
        Deliberately NOT printed as `GOAL` above, which is the prompt's goal
        text; saying both "GOAL" would be one word for two mechanisms."""
        goal = spec.get("goal") or {}
        when = goals_mod.when_of(goal)
        if not when:
            return []
        actions = goals_mod.actions_of(goal) or ["none"]
        line = (f"SUCCESS {when.get('metric')} {when.get('op')} {when.get('value')} "
                f"THEN {', '.join(actions)}")
        try:
            act = self._active_state()
            row = next((e for e in (act.get("engines") or [])
                        if e.get("project_id") == pid), None)
            fired = (row or {}).get("goal") or {}
            if fired.get("met"):
                when = ""
                try:
                    when = " @ " + time.strftime(
                        "%Y-%m-%d %H:%M",
                        time.localtime(float(fired.get("met_at"))))
                except (TypeError, ValueError):
                    when = ""
                line += f" [MET gen {fired.get('met_generation')}{when}]"
        except Exception:
            pass
        return [line]

    def cmd_run(self, arg: str) -> str:
        """Start the sidecar. KAISEN evolves FOREVER by default; goals are
        optional flags: RUN <n> = stop after n scored generations,
        RUN FOR <secs> = time budget (paused time excluded — the budget
        only burns while the engine runs), RUN WITH <k> = k parallel LLM
        pipelines.  When BOTH a count and a budget are given, the run ends
        at whichever comes first.  RUN ALL [FOR <secs>] [WITH <k>] starts
        every pool member at once.  Always returns immediately — use WAIT
        to synchronize, STATUS/BUDGET to watch, STOP to end."""
        tokens = arg.split()
        if tokens and tokens[0].strip().upper().rstrip(":,") in ("ALL", "EVERY", "EVERYTHING"):
            return self.cmd_run_all(" ".join(tokens[1:]))
        gen_target: Optional[int] = None
        budget: Optional[float] = None
        parallel_gens: Optional[int] = None
        pid: Optional[str] = None
        # One pass: flags may appear in any order; the budget value must
        # NOT also parse as a generation count ("RUN FOR 21600" = 21600s
        # budget, not 21600 generations).
        i = 0
        while i < len(tokens):
            t = tokens[i]
            u = t.upper().rstrip(":,s")
            if u in ("FOR", "BUDGET", "TIME"):
                if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                    budget = float(tokens[i + 1])
                    i += 2
                    continue
                i += 1
                continue
            if u in ("WITH", "USING"):
                if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                    parallel_gens = max(1, int(tokens[i + 1]))
                    i += 2
                    continue
                i += 1
                continue
            if u == "ON":
                if i + 1 < len(tokens):
                    pid = tokens[i + 1].strip().lower()
                    i += 2
                    continue
                i += 1
                continue
            if t.isdigit() and gen_target is None:
                gen_target = int(t)
            i += 1
        pid = pid or self._need_project()

        sw = self.client.call("POST", "/api/engine/switch", {"project_id": pid}, read_timeout=60.0)
        if not sw.get("ok"):
            raise KaiError(f"engine switch failed: {sw.get('error')}")
        if parallel_gens:
            res = self.client.call("POST", "/api/engine/parallel_gens",
                                   {"parallel_gens": parallel_gens, "project_id": pid},
                                   read_timeout=60.0)
            parallel_gens = int(res.get("parallel_gens", parallel_gens))
        entry = self._engine_entry(pid)
        start_gen = int(entry.get("generation", 0))
        start_best = (entry.get("best") or {}).get("fitness")
        # Progress is measured in SCORED outcomes (iteration history), not
        # the engine's generation counter — that increments when the
        # producer QUEUES a candidate, before it is ever scored.
        iterations = self.client.call("GET", f"/api/iterations?project_id={pid}", read_timeout=10.0)
        hist0 = iterations if isinstance(iterations, list) else iterations.get("iterations", [])
        start_hist = len(hist0)
        self.client.call("POST", "/api/engine/pause", {"paused": False, "project_id": pid}, read_timeout=60.0)
        self._run_goal = {
            "pid": pid,
            "gen_target": gen_target,
            "ts_deadline": (time.time() + budget) if budget else None,
            "start_gen": start_gen,
            "start_hist": start_hist,
            "start_best": start_best,
        }
        self._run_goals = []
        self._save_run_state()
        desc_parts = []
        desc_parts.append(f"{gen_target} generations" if gen_target else "forever")
        if budget:
            desc_parts.append(f"budget {budget:.0f}s")
        if parallel_gens:
            desc_parts.append(f"with {parallel_gens} parallel generations")
        return (f"OK running {', '.join(desc_parts)} on {pid} in the background — WAIT to synchronize, "
                f"STATUS/BUDGET to watch, STOP to end")

    def cmd_run_all(self, arg: str) -> str:
        """Start every pool member at once: RUN ALL [FOR <secs>] [WITH <k>].
        Each project gets the same time budget (paused time excluded) and
        pipeline count; no per-project generation targets — keep it simple.
        Optional: only the pool is touched, nothing else is required."""
        tokens = arg.split()
        budget: Optional[float] = None
        parallel_gens: Optional[int] = None
        i = 0
        while i < len(tokens):
            t = tokens[i]
            u = t.upper().rstrip(":,s")
            if u in ("FOR", "BUDGET", "TIME"):
                if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                    budget = float(tokens[i + 1])
                    i += 2
                    continue
                i += 1
                continue
            if u in ("WITH", "USING"):
                if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                    parallel_gens = max(1, int(tokens[i + 1]))
                    i += 2
                    continue
                i += 1
                continue
            i += 1
        act = self._active_state()
        pool = act.get("engines") or []
        if not pool:
            raise KaiError("no engines in the pool — start projects first (RUN <pid> for each)")
        now = time.time()
        goals: List[Dict[str, Any]] = []
        for e in pool:
            pid = e.get("project_id")
            self.client.call("POST", "/api/engine/switch", {"project_id": pid}, read_timeout=60.0)
            if parallel_gens:
                self.client.call("POST", "/api/engine/parallel_gens",
                                 {"parallel_gens": parallel_gens,
                                  "project_id": pid}, read_timeout=60.0)
            self.client.call("POST", "/api/engine/pause", {"paused": False, "project_id": pid}, read_timeout=60.0)
            entry = self._engine_entry(pid)
            goals.append({
                "pid": pid,
                "gen_target": None,
                "ts_deadline": (now + budget) if budget else None,
                "start_gen": int(entry.get("generation", 0)),
                "start_hist": self._hist_len(pid),
                "start_best": (entry.get("best") or {}).get("fitness"),
            })
        self._run_goals = goals
        self._run_goal = None
        self._save_run_state()
        desc = f"{len(goals)} pool projects"
        if budget:
            desc += f", budget {budget:.0f}s each"
        if parallel_gens:
            desc += f", {parallel_gens} parallel generations each"
        return (f"OK running all {desc} in the background — WAIT to synchronize, "
                f"STATUS/BUDGET to watch, STOP to end")

    def _hist_len(self, pid: Optional[str] = None) -> int:
        path = f"/api/iterations?project_id={pid}" if pid else "/api/iterations"
        iterations = self.client.call("GET", path, read_timeout=10.0)
        hist = iterations if isinstance(iterations, list) else iterations.get("iterations", [])
        return len(hist)

    def _run_progress(self, goal: Dict[str, Any], st: Dict[str, Any]) -> str:
        done = max(0, self._hist_len(goal.get("pid")) - goal["start_hist"])
        if goal["gen_target"]:
            return f"{done}/{goal['gen_target']} generations scored"
        return f"{done} generations scored since gen {goal['start_gen']}"

    def _run_finished(self, goal: Dict[str, Any], st: Dict[str, Any]) -> bool:
        if goal["gen_target"] and self._hist_len(goal.get("pid")) >= goal["start_hist"] + goal["gen_target"]:
            return True
        if goal["ts_deadline"] and time.time() >= goal["ts_deadline"]:
            return True
        return False

    def _engine_entry(self, pid: str) -> Dict[str, Any]:
        """The engine pool entry for one project (multi-engine safe): the
        selected-engine snapshot only describes ONE engine — always read
        the goal's own row."""
        act = self._active_state()
        for e in act.get("engines", []) or []:
            if e.get("project_id") == pid:
                return {"generation": e.get("generation", 0),
                        "paused": e.get("paused", False),
                        "best": {"fitness": e.get("best_fitness")},
                        "spec_revision": e.get("spec_revision"),
                        "autofix": e.get("autofix"),
                        "valid_rate": e.get("valid_rate"),
                        "fuzzy_top_n": e.get("fuzzy_top_n"),
                        "workers": e.get("workers")}
        return {"generation": 0, "paused": False, "best": {}}

    def _run_summary(self, goal: Dict[str, Any], done: bool) -> str:
        st = self._engine_entry(goal.get("pid"))
        completed = max(0, self._hist_len(goal.get("pid")) - goal["start_hist"])
        best = st.get("best") or {}
        target = goal["gen_target"]
        head = (f"OK {'reached ' + str(target) + ' generations' if done and target else 'budget elapsed' if done else 'progress'} "
                f"— {completed} generation(s) scored "
                f"(best fitness {fmt_num(goal['start_best'])} -> {fmt_num(best.get('fitness'))})")
        lines = [head]
        if best.get("metrics"):
            lines.append("BEST METRICS " + " ".join(f"{k}={fmt_num(v)}" for k, v in best["metrics"].items()))
        iterations = self.client.call("GET", f"/api/iterations?project_id={goal.get('pid')}", read_timeout=10.0)
        hist = iterations if isinstance(iterations, list) else iterations.get("iterations", [])
        if hist:
            counts: Dict[str, int] = {}
            tail = []
            for h in hist[-8:]:
                oc = str(h.get("outcome", "?"))
                counts[oc] = counts.get(oc, 0) + 1
                tail.append(f"  gen{h.get('iteration')}: {oc} {str(h.get('detail', ''))[:80]}")
            lines.append("OUTCOMES " + " ".join(f"{k}x{v}" for k, v in counts.items()))
            lines.extend(tail[-4:])
        return "\n".join(lines)

    def cmd_wait(self, arg: str) -> str:
        """Block until the in-flight run reaches its goal (or the timeout);
        on a forever run, snapshots progress after <secs> (default 60)."""
        if self._run_goals:
            return self._wait_all(arg)
        goal = self._run_goal
        if not goal:
            raise KaiError("no run in progress — RUN first (STOP ended the last one?)")
        tokens = arg.split()
        secs = float(tokens[0]) if tokens and tokens[0].isdigit() else None
        has_target = bool(goal["gen_target"] or goal["ts_deadline"])
        timeout = secs or (3600.0 if has_target else 60.0)
        deadline = time.time() + timeout
        while True:
            st = self._engine_entry(goal["pid"])
            if self._run_finished(goal, st):
                self.client.call("POST", "/api/engine/pause",
                                 {"paused": True, "project_id": goal["pid"]}, read_timeout=60.0)
                self._run_goal = None
                self._run_goals = []
                self._save_run_state()
                return self._run_summary(goal, done=True)
            if st.get("paused"):
                # Paused time does not burn the wall-clock budget — slide the
                # deadline forward so the remaining budget survives the pause.
                if goal["ts_deadline"]:
                    goal["ts_deadline"] += 2.0
                    self._save_run_state()
                break
            if time.time() >= deadline:
                break
            time.sleep(2.0)
        st = self._engine_entry(goal["pid"])
        state = "paused externally" if st.get("paused") else "still running"
        return (f"OK {state} — " + self._run_progress(goal, st)
                + f", best fitness {fmt_num((st.get('best') or {}).get('fitness'))} — WAIT again or STOP")

    def _wait_all(self, arg: str) -> str:
        """Block until EVERY pool member in the RUN ALL batch finishes (or
        the client-side timeout).  Paused engines don't burn their budget."""
        goals = list(self._run_goals)
        tokens = arg.split()
        secs = float(tokens[0]) if tokens and tokens[0].isdigit() else None
        has_target = any(g["ts_deadline"] for g in goals)
        timeout = secs or (3600.0 if has_target else 60.0)
        deadline = time.time() + timeout
        finished: List[Dict[str, Any]] = []
        while time.time() < deadline:
            for g in goals:
                st = self._engine_entry(g["pid"])
                if self._run_finished(g, st):
                    if g not in finished:
                        finished.append(g)
                elif st.get("paused") and g["ts_deadline"]:
                    g["ts_deadline"] += 2.0
                    self._save_run_state()
            if len(finished) == len(goals):
                for g in finished:
                    self.client.call("POST", "/api/engine/pause",
                                     {"paused": True, "project_id": g["pid"]}, read_timeout=60.0)
                self._run_goals = []
                self._run_goal = None
                self._save_run_state()
                rows = "; ".join(
                    f"{g['pid']} finished ({max(0, self._hist_len(g['pid']) - g['start_hist'])} scored)"
                    for g in finished)
                return f"OK all {len(goals)} runs complete — {rows}"
            time.sleep(2.0)
        return f"OK {len(finished)}/{len(goals)} finished — WAIT again or STOP"

    def cmd_workers(self, arg: str) -> str:
        """WORKERS <n> [ON <pid>] — resize the SHARED worker pool.

        The same knob as the dashboard's worker chip, and REMEMBERED across
        restarts (engine_pool.json), so a size set from KAI and a size set
        from the GUI cannot disagree after a restart.  With no <n>, report
        the size and the project's job limits.
        """
        tokens = arg.split()
        upper = [t.upper() for t in tokens]
        pid = ""
        if "ON" in upper:
            i = upper.index("ON")
            pid = tokens[i + 1] if i + 1 < len(tokens) else ""
            tokens = tokens[:i]
        count: Optional[int] = None
        for t in tokens:
            if t.isdigit():
                count = int(t)
                break
        body: Dict[str, Any] = {}
        if pid:
            body["project_id"] = pid
        if count is not None:
            body["count"] = count
        res = self.client.call("POST", "/api/engine/workers", body,
                               read_timeout=60.0)
        if res.get("error"):
            raise KaiError(str(res["error"]))
        size = res.get("workers")
        parts = [f"OK worker pool {size if size is not None else '?'} process(es) — SHARED by all active projects"]
        if count is not None:
            parts.append("— remembered across restarts")
        lim = res.get("limits") or {}
        if lim:
            parts.append(f"| {res.get('project_id') or 'project'}: max jobs "
                         f"{lim.get('max_workers') or 'no cap (shared)'}, reserved "
                         f"{lim.get('reserve_workers') or 'none'}")
        return " ".join(parts)

    # -- telegram channel -------------------------------------------------
    def _telegram_status(self) -> str:
        """One line: is the channel usable, and where does the token come from."""
        cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
        tg = cfg.get("telegram") or {}
        token = "set" if tg.get("token_set") else "NOT set"
        src = tg.get("token_source") or "unset"
        chat = tg.get("chat_id") or "NOT set"
        ready = "ready to send" if (tg.get("token_set") and tg.get("chat_id")) else "incomplete"
        return f"token {token} (from {src}), chat {chat} — {ready}"

    def cmd_telegram(self, arg: str) -> str:
        """The Telegram channel — and no secrets through the chat.

        TELEGRAM              status: token set? from where? chat set? ready?
        TELEGRAM LOAD         copy KAISEN_TG_TOKEN / KAISEN_TG_CHAT_ID from
                              the environment into secrets.json (0600,
                              gitignored) — neither value travels through KAI
        TELEGRAM CHECK        ask Telegram (getMe) whether the token works

        Typing the token or the chat id through KAI is refused on purpose:
        a value typed into a session lands in that session's transcript.
        """
        tokens = arg.split()
        verb = tokens[0].upper() if tokens else ""
        value = " ".join(tokens[1:]).strip()
        if verb in ("", "STATUS"):
            return f"OK telegram {self._telegram_status()}"
        if verb == "LOAD":
            res = self.client.call("POST", "/api/telegram/load_env", {}, read_timeout=30.0)
            if res.get("error"):
                raise KaiError(str(res["error"]))
            return f"OK telegram token loaded from the environment — {self._telegram_status()}"
        if verb == "CHECK":
            res = self.client.call("POST", "/api/telegram/check", {}, read_timeout=60.0)
            if not res.get("ok"):
                raise KaiError(f"telegram token rejected: {res.get('error')}")
            who = f"@{res['username']}" if res.get("username") else (res.get("name") or "bot")
            return f"OK telegram token works — {who}"
        if verb == "CHAT":
            # Same rule as the token: the chat id is stored as a secret (it
            # says WHERE the bot talks), and a value typed into a session
            # lands in that session's transcript.
            raise KaiError("the chat id is never typed through KAI — set "
                           "KAISEN_TG_CHAT_ID and run TELEGRAM LOAD, or use "
                           "Settings → Telegram")
        if verb in ("TOKEN", "KEY"):
            # Deliberately NOT a command: a secret typed into a KAI session
            # lands in the transcript.  Say how to do it instead.
            raise KaiError("the token is never typed through KAI — put it in "
                           "KAISEN_TG_TOKEN and run TELEGRAM LOAD, or use "
                           "Settings → Telegram")
        raise KaiError("TELEGRAM [STATUS|LOAD|CHECK]")

    # -- success goal (criterion, actions, message, attachments) ----------
    def _success_line(self, goal: Dict[str, Any]) -> str:
        when = goals_mod.when_of(goal)
        if not when:
            return "no goal"
        actions = ", ".join(goals_mod.actions_of(goal)) or "none"
        extra = []
        if goal.get("message"):
            n = len(str(goal["message"]).splitlines())
            extra.append(f"message {n} line(s)")
        if goal.get("attach"):
            extra.append("attach " + ",".join(goals_mod.attachments_of(goal)))
        return (f"goal {when.get('metric')} {when.get('op')} {when.get('value')} "
                f"THEN {actions}" + (f" ({'; '.join(extra)})" if extra else ""))

    def _put_spec(self, pid: str, spec: Dict[str, Any]) -> None:
        res = self.client.call("PUT", f"/api/projects/{pid}/spec", {"spec": spec},
                               read_timeout=30.0)
        if not res.get("ok"):
            raise KaiError(str(res.get("error") or "spec rejected"))

    def _goal_met_note(self, pid: str) -> List[str]:
        """`MET gen N on <date>` when this goal already fired (state, not the
        engine: a finished project may not be in the pool)."""
        try:
            act = self._active_state()
            row = next((e for e in (act.get("engines") or [])
                        if e.get("project_id") == pid), None)
            fired = (row or {}).get("goal") or {}
            if not fired.get("met"):
                return []
            when = ""
            try:
                when = " on " + time.strftime("%Y-%m-%d %H:%M",
                                              time.localtime(float(fired.get("met_at"))))
            except (TypeError, ValueError):
                pass
            return [f"MET gen {fired.get('met_generation')}{when}"]
        except Exception:
            return []

    def cmd_success(self, arg: str, lines: Optional[List[str]] = None) -> str:
        """The project's SUCCESS goal — criterion, actions, custom message.

        SUCCESS                                    show the goal (+ MET, if fired)
        SUCCESS <metric> <op> <value> [THEN a,b]   set the criterion/actions
        SUCCESS THEN stop,telegram                 change only the actions
        SUCCESS MESSAGE <text>                     set a one-line message
        SUCCESS MESSAGE + lines + END              set a multi-line message
        SUCCESS ATTACH champion,llm_output,prompt  files to send
        SUCCESS CLEAR                              drop message + attachments
        SUCCESS OFF                                remove the goal

        The message variables ({project} {goal} {seen} {generation} {datetime}
        {fitness} {metrics} {detail} {actions} …) are validated server-side:
        a typo comes back as ERR, never as a message with blank spots.
        """
        pid = self._need_project()
        spec = (self.client.call("GET", f"/api/projects/{pid}/spec",
                                 read_timeout=10.0) or {}).get("spec") or {}
        if not spec:
            raise KaiError(f"project '{pid}' not found")
        goal = dict(spec.get("goal") or {})
        text = " ".join(arg.split())
        upper = text.upper()

        if not text:
            if not goals_mod.when_of(goal):
                return (f"OK {pid} has no goal — set one with "
                        f"`SUCCESS <metric> <op> <value> THEN stop,telegram`")
            out = [f"OK {self._success_line(goal)}"]
            if goal.get("message"):
                out.append("MESSAGE:")
                out.extend("  " + ln for ln in str(goal["message"]).splitlines())
            if goal.get("attach"):
                out.append("ATTACH " + ", ".join(goals_mod.attachments_of(goal)))
            out.extend(self._goal_met_note(pid))
            return "\n".join(out)

        if upper == "OFF":
            if not goal:
                return f"OK {pid} has no goal"
            spec.pop("goal", None)
            self._put_spec(pid, spec)
            return f"OK {pid}: goal removed — nothing will stop this project now"

        if upper == "CLEAR":
            for key in ("message", "attach"):
                goal.pop(key, None)
            spec["goal"] = goal
            self._put_spec(pid, spec)
            return f"OK {pid}: message and attachments cleared — {self._success_line(goal)}"

        if upper.startswith("MESSAGE"):
            body = text[len("MESSAGE"):].strip()
            if body:
                msg = body
            elif lines:
                msg = "\n".join(lines)
            else:
                raise KaiError("SUCCESS MESSAGE needs text: `SUCCESS MESSAGE <text>` "
                               "or `SUCCESS MESSAGE` + lines + END")
            if "telegram" not in goals_mod.actions_of(goal):
                raise KaiError("the message needs the telegram action first — "
                               "`SUCCESS <metric> <op> <value> THEN telegram,stop`")
            goal["message"] = msg
            spec["goal"] = goal
            self._put_spec(pid, spec)
            return (f"OK {pid}: message set ({len(msg.splitlines())} line(s)) — "
                    f"{self._success_line(goal)}")

        if upper.startswith("ATTACH"):
            raw = text[len("ATTACH"):].strip()
            names = [n for n in re.split(r"[,\s]+", raw) if n]
            if names and names[0].lower() in ("none", "clear", "off", "-"):
                goal.pop("attach", None)
                what = "attachments cleared"
            else:
                goal["attach"] = names
                what = "attachments " + ",".join(names)
            if "telegram" not in goals_mod.actions_of(goal):
                raise KaiError("attachments need the telegram action first — "
                               "`SUCCESS <metric> <op> <value> THEN telegram,stop`")
            spec["goal"] = goal
            self._put_spec(pid, spec)
            return f"OK {pid}: {what} — {self._success_line(goal)}"

        # criterion form: <metric> <op> <value> [THEN action,action]
        head, then_names = text, None
        split = re.split(r"\bTHEN\b", text, maxsplit=1, flags=re.IGNORECASE)
        if len(split) == 2:
            head = split[0].strip()
            then_names = [n for n in re.split(r"[,\s]+", split[1].strip()) if n]
        parts = head.split()
        if not parts and then_names:
            if not goals_mod.when_of(goal):
                raise KaiError("set the criterion first: "
                               "`SUCCESS <metric> <op> <value> THEN ...`")
            goal["then"] = then_names
        elif len(parts) == 3:
            metric, op, raw_value = parts
            try:
                value = float(raw_value)
            except ValueError:
                raise KaiError(f"'{raw_value}' is not a number — "
                               f"`SUCCESS <metric> <op> <value>`")
            goal["when"] = {"metric": metric, "op": op,
                            "value": int(value) if value.is_integer() else value}
            if then_names:
                goal["then"] = then_names
        else:
            raise KaiError("SUCCESS [<metric> <op> <value> [THEN action,action]] | "
                           "MESSAGE [<text>] | ATTACH <names> | CLEAR | OFF")
        spec["goal"] = goal
        self._put_spec(pid, spec)
        return f"OK {pid}: {self._success_line(goal)}"

    def cmd_budget(self, arg: str) -> str:
        """Two forms:
          BUDGET                       — in-flight RUN budget (scored vs target, time left)
          BUDGET SERVER [<sid>] [SET max_tokens N reset R [max_generations N]]
                                       — per-server usage-budget status, or SET limits.
        The per-server budget caps how many tokens / generations a server may
        consume inside a reset window (e.g. "1M tokens every 3h").  Values
        parse forgivingly: N = 1000000 | 1M | 1,000,000 | 2.5M; R = 30s | 5m
        | 12h | 3d | 1w | 12:00:00 (= 12h).  An exhausted server drops out of
        routing until the window rolls over.  SET max_tokens '' clears a
        limit (0/off); BUDGET SERVER with no args shows every server's usage."""
        tokens = arg.split()
        # Per-server form: BUDGET SERVER ...
        if tokens and tokens[0].upper().rstrip(":,") in ("SERVER", "SERVERS", "LLM"):
            rest = tokens[1:]
            return self._budget_server(rest)

        # Else: in-flight RUN budget (existing behavior).
        if self._run_goals:
            lines = [f"OK {len(self._run_goals)} runs in flight:"]
            for g in self._run_goals:
                done = max(0, self._hist_len(g["pid"]) - g["start_hist"])
                rem = max(0.0, g["ts_deadline"] - time.time()) if g["ts_deadline"] else None
                lines.append(
                    f"  {g['pid']}: {done} scored"
                    + (f", {rem:.0f}s left" if rem is not None else ", no limit"))
            return "\n".join(lines)
        goal = self._run_goal
        if not goal:
            raise KaiError("no run in progress — RUN first (STOP ended the last one?)")
        done = max(0, self._hist_len(goal["pid"]) - goal["start_hist"])
        parts = []
        if goal["gen_target"]:
            parts.append(f"{done}/{goal['gen_target']} generations scored")
        else:
            parts.append("forever (no generation limit)")
        if goal["ts_deadline"]:
            parts.append(f"{max(0.0, goal['ts_deadline'] - time.time()):.0f}s remaining")
        return f"OK budget on {goal['pid']}: " + ", ".join(parts)

    def _budget_server(self, tokens: List[str]) -> str:
        """BUDGET SERVER [<sid>] [SET max_tokens <n> reset <r> max_generations <n>].
        No SET -> show status (all servers when no sid).  SET reconfigure the
        budget; a blank value ('' / 0 / off) clears that limit."""
        sid: Optional[str] = None
        set_mode = False
        patch: Dict[str, Any] = {}
        i = 0
        while i < len(tokens):
            u = tokens[i].upper().rstrip(":,")
            if u in ("SET", "SETTINGS", "CONFIG"):
                set_mode = True
                i += 1
            elif u in ("MAX_TOKENS", "TOKENS", "TOKEN") and i + 1 < len(tokens):
                patch["max_tokens"] = tokens[i + 1].strip()
                i += 2
            elif u in ("MAX_GENERATIONS", "GENERATIONS", "GENS", "MAX_GENS") and i + 1 < len(tokens):
                patch["max_generations"] = tokens[i + 1].strip()
                i += 2
            elif u in ("RESET", "EVERY", "WINDOW") and i + 1 < len(tokens):
                patch["reset"] = tokens[i + 1].strip()
                i += 2
            elif u in ("ON",):
                # BUDGET SERVER ON <pid> is NOT a thing; ignore for clarity
                i += 1
            else:
                sid = sid or tokens[i].lower()
                i += 1
        if set_mode:
            target = sid
            if not target:
                raise KaiError("BUDGET SERVER SET <sid> max_tokens <n> reset <r>")
            if not patch:
                raise KaiError("BUDGET SERVER SET needs at least one limit "
                               "(max_tokens/max_generations/reset)")
            res = self.client.call("POST", f"/api/servers/budget/{target}", patch, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(res.get("error", "budget set failed"))
            return self._budget_status_str(target, res.get("budget"))
        # Status mode
        if sid:
            res = self.client.call("GET", f"/api/servers/budget/{sid}", read_timeout=10.0)
            if not res.get("ok"):
                raise KaiError(res.get("error", "unknown server"))
            return self._budget_status_str(sid, res.get("budget"))
        # Summarize every server from /api/config + live /api/llm/status.
        cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
        servers = (cfg.get("llm") or {}).get("servers", [])
        if not servers:
            return "OK no servers configured"
        live = {}
        try:
            st = self.client.call("GET", "/api/llm/status", read_timeout=10.0)
            for r in (st.get("servers") or []):
                if r.get("budget"):
                    live[str(r.get("id"))] = r["budget"]
        except KaiError:
            pass
        lines = [f"OK {len(servers)} server(s) budget (BUDGET SERVER <sid> for detail):"]
        for s in servers:
            b = live.get(s.get("id")) or (s.get("budget") or {})
            flag = " EXHAUSTED" if b.get("exhausted") else ""
            lines.append(
                f"  {s.get('id'):10s} tokens {b.get('tokens_used', 0)}/{b.get('max_tokens') or '∞'}"
                f" gens {b.get('generations_used', 0)}/{b.get('max_generations') or '∞'}"
                f" reset_in {b.get('window_reset_in_s') or 'n/a'}s{flag}")
        return "\n".join(lines)

    @staticmethod
    def _budget_status_str(sid: str, b: Dict[str, Any]) -> str:
        if not b or not b.get("configured"):
            return f"OK {sid} budget: not configured (unlimited) — BUDGET SERVER {sid} SET max_tokens 1M reset 3h"
        state = "EXHAUSTED" if b.get("exhausted") else "OK"
        mt = "∞" if b.get("max_tokens") is None else f"{b.get('max_tokens'):,}"
        mg = "∞" if b.get("max_generations") is None else f"{b.get('max_generations'):,}"
        left = b.get("window_reset_in_s")
        left_s = "n/a" if left is None else f"{left:.0f}s"
        return (f"OK {sid} budget: {state} | tokens {b.get('tokens_used', 0):,}/{mt} "
                f"gens {b.get('generations_used', 0):,}/{mg} reset_in {left_s}")

    def cmd_pause(self, arg: str) -> str:
        body: Dict[str, Any] = {"paused": True}
        pid = self._parse_on(arg)
        if pid:
            body["project_id"] = pid
        elif self.project:
            body["project_id"] = self.project
        self.client.call("POST", "/api/engine/pause", body, read_timeout=60.0)
        return f"OK engine paused ({pid or self.project or 'all'})"

    def cmd_resume(self, arg: str) -> str:
        body: Dict[str, Any] = {"paused": False}
        pid = self._parse_on(arg)
        if pid:
            body["project_id"] = pid
        elif self.project:
            body["project_id"] = self.project
        self.client.call("POST", "/api/engine/pause", body, read_timeout=60.0)
        return f"OK engine running ({pid or self.project or 'all'})"

    def cmd_stop(self, arg: str) -> str:
        body: Dict[str, Any] = {}
        pid = self._parse_on(arg)
        if pid:
            body["project_id"] = pid
        elif self.project:
            body["project_id"] = self.project
        if self._run_goals:
            # RUN ALL: stop every project in the batch, not just the selected one.
            for g in self._run_goals:
                self.client.call("POST", "/api/engine/stop",
                                 {"project_id": g["pid"]}, read_timeout=60.0)
            n = len(self._run_goals)
            self._run_goals = []
            self._run_goal = None
            self._save_run_state()
            return f"OK stopped all {n} run-goal engines"
        self.client.call("POST", "/api/engine/stop", body, read_timeout=60.0)
        self._run_goal = None
        self._run_goals = []
        self._save_run_state()
        target = pid or self.project
        if target:
            return f"OK engine for project {target} stopped"
        return "OK engine stopped"

    def cmd_best(self, arg: str) -> str:
        pid = arg.strip() or self._need_project()
        # Route through the API so temp projects (under temp/) resolve too —
        # the old filesystem path only knew projects/<id> and would miss them.
        res = self.client.call("GET", f"/api/projects/{pid}/best", read_timeout=30.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "best unavailable"))
        head = (f"OK {res['project_id']} gen={res.get('generation')} lang={res.get('language')} "
                f"metrics: {' '.join(f'{k}={fmt_num(v)}' for k, v in (res.get('metrics') or {}).items()) or '-'}\n"
                f"PATH {res.get('source_path')}")
        return head + "\n" + (res.get("code") or "")

    def cmd_gen(self, arg: str) -> str:
        """GEN <n> [ON <pid>] — the FULL per-generation log: the prompt sent
        to the LLM, its RAW reply (reasoning included, un-truncated), the
        extracted program, and the diff vs the champion/baseline.  The live
        GENERATIONS window scrolls/clears too fast to read; GEN reads the
        persistent archive (runs/gen_NNNN/).  Defaults to the session
        project.  `RAW`/`CODE`/`PROMPT`/`DIFF` select one field, else all."""
        tokens = arg.split()
        gen: Optional[int] = None
        pid: Optional[str] = None
        field = None
        i = 0
        while i < len(tokens):
            w = tokens[i]
            u = w.upper().rstrip(":,")
            if w.isdigit() and gen is None:
                gen = int(w)
            elif u in ("ON", "PID", "PROJECT") and i + 1 < len(tokens):
                pid = tokens[i + 1].lower()
                i += 1
            elif u in ("RAW", "LLM", "OUTPUT"):
                field = "llm_raw"
            elif u in ("CODE", "CANDIDATE", "PROGRAM", "EXTRACTED"):
                field = "candidate"
            elif u in ("PROMPT",):
                field = "prompt"
            elif u in ("DIFF",):
                field = "diff"
            i += 1
        if gen is None:
            raise KaiError("GEN <n> [ON <pid>] — the generation number to read")
        pid = pid or self._need_project()
        res = self.client.call("GET", f"/api/projects/{pid}/gen/{gen}", read_timeout=20.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", f"gen {gen} unavailable"))
        lines = [f"OK {pid} gen {gen} ({res.get('language')}): "
                 f"{res.get('outcome') or '-'} fitness={fmt_num(res.get('fitness'))}"]
        if res.get("detail"):
            lines.append(f"  detail: {res.get('detail')}")
        if field in (None, "prompt"):
            if res.get("prompt"):
                lines.append(f"  PROMPT:\n{res['prompt']}")
        if field in (None, "llm_raw"):
            if res.get("llm_raw"):
                lines.append(f"  RAW LLM REPLY:\n{res['llm_raw']}")
        if field in (None, "candidate"):
            if res.get("candidate"):
                lines.append(f"  EXTRACTED PROGRAM:\n{res['candidate']}")
        if field in (None, "diff"):
            if res.get("diff"):
                lines.append(f"  DIFF:\n{res['diff']}")
        if res.get("repair"):
            lines.append(f"  REPAIR:\n{res['repair']}")
        # If no field produced output, tell the user why
        if len(lines) == 1:
            lines.append("  (no artifacts for this generation — it may not have reached the pipeline)")
        return "\n".join(lines)

    def cmd_fuzzy(self, arg: str) -> str:
        """Opt-in prompt diversity (KAI FUZZY <n>): n = 0 keeps the champion
        as the prompt basis (default); n > 0 seeds each generation's prompt
        with a RANDOM one of the top n scored iterations.  Also feeds the
        mule its own recent outcomes.  Runtime only — resets on restart."""
        tokens = arg.split()
        n = 0
        for t in tokens:
            if t.isdigit():
                n = int(t)
                break
        pid = self._parse_on(arg) or self._need_project()
        res = self.client.call("POST", "/api/engine/fuzzy",
                               {"project_id": pid, "top_n": n}, read_timeout=30.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "fuzzy failed"))
        eff = int(res.get("top_n", 0))
        state = f"ON (top {eff})" if eff else "OFF (champion only)"
        return f"OK {pid} fuzzy prompt basis: {state}"

    def cmd_score(self, arg: str) -> str:
        """Score an arbitrary file through the project's full
        build+verify+score pipeline — no engine, no run, no ceremony.
        Returns metrics + timings; the audit copy lands under runs/score_*."""
        tokens = arg.split()
        if not tokens:
            raise KaiError("SCORE <path> [ON <pid>] — the source file to score")
        path = tokens[0]
        pid = self._parse_on(" ".join(tokens[1:])) or self._need_project()
        res = self.client.call("POST", f"/api/projects/{pid}/score",
                               {"path": path}, read_timeout=600.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "score failed"))
        metrics = res.get("metrics") or {}
        timings = res.get("timings") or {}
        parts = " ".join(f"{k}={fmt_num(v)}" for k, v in metrics.items())
        tstr = f" ({', '.join(f'{k}={v:.1f}s' for k, v in timings.items())})" if timings else ""
        return f"OK {pid} scored {path}: {parts}{tstr} — audit: {res.get('gen_dir')}"

    def cmd_smoke(self, arg: str) -> str:
        pid = self._parse_on(arg) or arg.strip() or self._need_project()
        res = self.client.call("POST", f"/api/projects/{pid}/smoke", read_timeout=600.0)
        if not res.get("ok"):
            reason = (res.get("reason") or res.get("error") or "unknown")[:400]
            tail = (res.get("stderr_tail") or "")[:500]
            return f"ERR smoke {res.get('stage', '?')}: {reason}\nSTDERR {tail}".rstrip()
        return f"OK smoke passed metrics: {' '.join(f'{k}={fmt_num(v)}' for k, v in (res.get('metrics') or {}).items())}"

    def cmd_candidate(self, arg: str, lines: List[str]) -> str:
        lang = arg.strip() or None
        code = "\n".join(lines)
        if not code.strip():
            raise KaiError("CANDIDATE needs code lines ending with END")
        pid = self._need_project()
        act = self._active_state()
        if act.get("project_id") != pid:
            sw = self.client.call("POST", "/api/engine/switch", {"project_id": pid}, read_timeout=60.0)
            if not sw.get("ok"):
                raise KaiError(f"engine switch failed: {sw.get('error')}")
        body: Dict[str, Any] = {"code": code, "source": "kai", "project_id": pid}
        if lang:
            body["language"] = lang
        res = self.client.call("POST", "/api/queue/custom_code", body, read_timeout=60.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "queue failed"))
        return f"OK queued as generation {res.get('generation')} on {pid} — RESUME or RUN to execute"

    def cmd_snapshot(self, arg: str) -> str:
        tokens = arg.split()
        action = tokens[0].lower().rstrip(":,") if tokens else "list"
        pid: Optional[str] = None
        for i, t in enumerate(tokens):
            if t.upper() == "ON" and i + 1 < len(tokens):
                pid = tokens[i + 1].strip().lower()
        if action in ("list", "ls"):
            path = f"/api/snapshots?project_id={pid}" if pid else "/api/snapshots"
            res = self.client.call("GET", path, read_timeout=10.0)
            snaps = res.get("snapshots", [])
            if not snaps:
                return "OK no snapshots"
            rows = "\n".join(f"  {s.get('id')} {s.get('created', s.get('time', '?'))} {s.get('reason', '')}"
                             for s in snaps[:20])
            return f"OK {len(snaps)} snapshot(s):\n" + rows
        if action in ("take", "save"):
            body: Dict[str, Any] = {"reason": "kai"}
            if pid:
                body["project_id"] = pid
            res = self.client.call("POST", "/api/snapshots", body, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(res.get("error", "snapshot failed"))
            return f"OK snapshot {res.get('id')}"
        if action in ("restore", "undo", "rollback"):
            sid = None
            for i, t in enumerate(tokens):
                if t.lower().rstrip(":,") in ("restore", "undo", "rollback") and i + 1 < len(tokens):
                    sid = tokens[i + 1].strip()
            if not sid:
                raise KaiError("SNAPSHOT RESTORE <id> — list snapshots first")
            body: Dict[str, Any] = {"id": sid}
            if pid:
                body["project_id"] = pid
            res = self.client.call("POST", "/api/snapshots/restore", body, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(res.get("error", "restore failed"))
            return "OK restored"
        raise KaiError("SNAPSHOT [LIST|TAKE|RESTORE <id>] [ON <pid>]")

    def cmd_servers(self, arg: str) -> str:
        cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
        llm = cfg.get("llm", {})
        servers = llm.get("servers", [])
        active = llm.get("active_ids", [])
        if not servers:
            return "OK no LLM servers configured (dashboard -> Settings -> LLM Servers)"
        # Live load when engines are up (per-server inflight/tps, aggregated
        # across every running project engine).
        load: Dict[str, Dict[str, Any]] = {}
        try:
            st = self.client.call("GET", "/api/llm/status", read_timeout=10.0)
            for r in st.get("servers") or []:
                load[str(r.get("id"))] = r
        except KaiError:
            pass
        free_total = 0
        lines = [f"OK {len(servers)} server(s), active: {' '.join(active) or '-'}"]
        for s in servers:
            sid = str(s.get("id"))
            row = load.get(sid) or {}
            inflight = int(row.get("inflight", 0) or 0)
            maxc = int(s.get("max_concurrent", 1) or 1)
            free = max(0, maxc - inflight)
            free_total += free if s.get("enabled", True) and sid in active else 0
            tps = row.get("tps")
            tier = row.get("tier") or s.get("tier") or "small"
            smart = row.get("smartness") or s.get("smartness") or {"tiny": 2.0, "small": 5.0, "large": 8.0}.get(tier, 5.0)
            cost_in = float(s.get("cost_in", 0) or 0)
            cost_out = float(s.get("cost_out", 0) or 0)
            ctx = s.get("context_window") or "?"
            cost = f"${cost_in}/{cost_out}" if (cost_in or cost_out) else "free"
            flags = []
            if not s.get("enabled", True):
                flags.append("disabled")
            elif sid not in active:
                flags.append("inactive")
            if row.get("banned"):
                flags.append("banned")
            if row.get("online") is False:
                flags.append("offline")
            lines.append(f"  {sid} | {s.get('label') or '-'} | {s.get('type')} | "
                         f"{s.get('url') or s.get('base_url') or '-'} | "
                         f"tier {tier} smart {smart} ctx {ctx} | $/Mtok {cost} | "
                         f"free {free}/{maxc} | tps {tps if tps is not None else '-'}"
                         + (f" | {' '.join(flags)}" if flags else ""))
        lines.append(f"FREE SLOTS {free_total}")
        return "\n".join(lines)

    def cmd_hashtags(self, arg: str) -> str:
        """HASHTAGS [<pid>] | SET <pid> <tag>[,<tag>...]|none — inspect or
        change the opt-in candidate-sharing hashtags (same hashtag + same
        code identity shares generated code; scores stay per-project)."""
        text = (arg or "").strip()
        parts = text.split()
        if len(parts) >= 3 and parts[0].upper() == "SET":
            pid, raw = parts[1], parts[2]
            tags = [] if raw.lower() in ("none", "-", "[]") else [
                x for x in re.split(r"[,\s]+", raw) if x]
            res = self.client.call("PUT", f"/api/projects/{pid}/hashtags",
                                   {"hashtags": tags}, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(str(res.get("error") or "hashtag update failed"))
            hs = res.get("hashtags") or []
            return f"OK {pid}: hashtags {', '.join('#'+h for h in hs) if hs else 'none'}"
        data = self.client.call("GET", "/api/projects", read_timeout=10.0)
        rows = data.get("projects") or []
        if len(parts) == 1:
            pid = parts[0]
            row = next((r for r in rows if r.get("id") == pid), None)
            if row is None:
                raise KaiError(f"project '{pid}' not found")
            hs = row.get("hashtags") or []
            return f"OK {pid}: hashtags {', '.join('#'+h for h in hs) if hs else 'none'}"
        if parts:
            raise KaiError("HASHTAGS [<pid>] | HASHTAGS SET <pid> <tag>[,<tag>...]|none")
        tagged = [(r.get("id"), r.get("hashtags") or []) for r in rows
                  if r.get("hashtags")]
        if not tagged:
            return "OK no project hashtags"
        return "OK " + "; ".join(f"{pid}={','.join('#'+h for h in hs)}"
                                 for pid, hs in tagged)

    def cmd_sets(self, arg: str) -> str:
        """SETS [<pid>] | ADD <sid> <pid>... | REMOVE <sid> <pid>... |
        SET <pid> <sid>[,<sid>...]|none — inspect or change set membership."""
        text = (arg or "").strip()
        if not text:
            data = self.client.call("GET", "/api/sets", read_timeout=10.0)
            rows = data.get("sets") or []
            active = data.get("active")
            if not rows:
                return "OK no sets defined — create one in the dashboard (Sets)"
            lines = [f"OK {len(rows)} set(s), active: {active or '-'}"]
            for s in rows:
                mark = "*" if s.get("id") == active else " "
                lines.append(
                    f" {mark} {s.get('id')} | {s.get('name') or '-'} | "
                    f"members {s.get('members', 0)} | running {s.get('running', 0)}")
            return "\n".join(lines)

        parts = text.split()
        verb = parts[0].upper()
        if verb == "ADD":
            if len(parts) < 3:
                raise KaiError("SETS ADD <set-id> <project-id> [<project-id> ...]")
            sid, pids = parts[1], parts[2:]
            res = self.client.call("POST", f"/api/sets/{sid}/members",
                                   {"project_ids": pids}, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(str(res.get("error") or "set add failed"))
            msg = f"OK {sid}: added {', '.join(res.get('added') or pids)}"
            if res.get("started"):
                msg += f"; started {', '.join(res['started'])}"
            return msg

        if verb == "REMOVE":
            if len(parts) < 3:
                raise KaiError("SETS REMOVE <set-id> <project-id> [<project-id> ...]")
            sid, pids = parts[1], parts[2:]
            removed, stopped = [], []
            for pid in pids:
                res = self.client.call("DELETE", f"/api/sets/{sid}/members/{pid}",
                                       read_timeout=30.0)
                if not res.get("ok"):
                    raise KaiError(str(res.get("error") or f"remove {pid} failed"))
                removed.append(str(res.get("removed") or pid))
                stopped.extend(res.get("stopped") or [])
            msg = f"OK {sid}: removed {', '.join(removed)}"
            if stopped:
                msg += f"; stopped {', '.join(stopped)}"
            return msg

        if verb == "SET":
            if len(parts) != 3:
                raise KaiError("SETS SET <project-id> <set-id>[,<set-id>...] | none")
            pid, raw = parts[1], parts[2]
            if raw.lower() in ("none", "-", "[]"):
                ids: List[str] = []
            else:
                ids = [x for x in re.split(r"[,\s]+", raw) if x]
            res = self.client.call("PUT", f"/api/projects/{pid}/sets",
                                   {"set_ids": ids}, read_timeout=30.0)
            if not res.get("ok"):
                raise KaiError(str(res.get("error") or "set membership failed"))
            tags = res.get("tags") or []
            msg = f"OK {pid}: sets {', '.join(tags) if tags else 'none'}"
            if res.get("added"):
                msg += f"; added {', '.join(res['added'])}"
            if res.get("removed"):
                msg += f"; removed {', '.join(res['removed'])}"
            if res.get("started"):
                msg += f"; started {', '.join(res['started'])}"
            if res.get("stopped"):
                msg += f"; stopped {', '.join(res['stopped'])}"
            return msg

        if len(parts) == 1:
            pid = parts[0]
            data = self.client.call("GET", "/api/projects", read_timeout=10.0)
            row = next((r for r in (data.get("projects") or [])
                        if r.get("id") == pid), None)
            if row is None:
                raise KaiError(f"project '{pid}' not found")
            tags = row.get("tags") or []
            return f"OK {pid}: sets {', '.join(tags) if tags else 'none'}"
        raise KaiError("SETS [<pid>] | ADD <sid> <pid>... | "
                       "REMOVE <sid> <pid>... | SET <pid> <sid>[,<sid>...]|none")

    def cmd_modelcheck(self, arg: str) -> str:
        """MODELCHECK [<sid>] — verify a server's STREAMING path (what a
        generation + the GUI live view use). check_health only proves the
        endpoint answers; this reports first-token latency, whether content
        actually makes it to the stream, and the prefill tps — so 'it
        generates in the model log but KAISEN's chat stays empty' is
        diagnosed immediately. Defaults to the first active server."""
        sid = arg.strip().lower()
        if not sid:
            cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
            active = (cfg.get("llm") or {}).get("active_ids") or []
            if not active:
                raise KaiError("MODELCHECK <sid> — no active server")
            sid = active[0]
        res = self.client.call("POST", f"/api/servers/modelcheck/{sid}", {}, read_timeout=300.0)
        if not res.get("ok"):
            # ok is False either from an error OR a diagnostic-only failure:
            if res.get("error"):
                return f"ERR {res['error']}"
            return ("ERR model unreachable via the streaming path — "
                    "it answers a ping but delivers no stream")
        reply = (res.get("reply") or "").strip()
        if res.get("empty"):
            verdict = "EMPTY — server produces no streamed content"
        elif res.get("first_token_s") is not None and res.get("first_token_s", 0) > 30:
            verdict = (f"SLOW prefill ({res['first_token_s']}s to first token) — "
                       f"fine but the chat view will look empty during the wait")
        else:
            verdict = "OK"
        lines = [f"OK modelcheck {sid}: {res.get('chars')} chars, "
                 f"first_token={res.get('first_token_s')}s "
                 f"ttft={res.get('ttft_s')}s total={res.get('total_s')}s "
                 f"prefill_tps={res.get('prefill_tps')}"]
        lines.append(f"  {verdict}")
        lines.append(f"  reply: {reply[:80]!r}")
        return "\n".join(lines)

    def cmd_logs(self, arg: str) -> str:
        """LOGS [pid] [lines <n>] [grep <text>] — the running engine's
        recent log lines from the in-memory buffer. Defaults: the session
        project (or the selected engine), last 100 lines. grep is a
        case-insensitive substring match over the timestamped lines.
        Args parse from any order; an unrecognized bare word is treated as
        the project id (LOGS fib-mod-rust lines 200)."""
        tokens = arg.split()
        pid: Optional[str] = None
        lines: Optional[int] = None
        grep: Optional[str] = None
        i = 0
        while i < len(tokens):
            u = tokens[i].upper().rstrip(":,")
            if u in ("LINES", "N") and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                lines = int(tokens[i + 1])
                i += 2
            elif u in ("GREP", "MATCH") and i + 1 < len(tokens):
                grep = " ".join(tokens[i + 1:])
                i = len(tokens)
            elif u in ("ON", "PID", "PROJECT") and i + 1 < len(tokens):
                pid = tokens[i + 1].lower()
                i += 2
            else:
                pid = pid or tokens[i].lower()
                i += 1
        from urllib.parse import quote
        qs: List[str] = []
        if pid:
            qs.append(f"project_id={quote(pid)}")
        if lines:
            qs.append(f"lines={lines}")
        if grep:
            qs.append(f"grep={quote(grep)}")
        path = "/api/engine/logs" + ("?" + "&".join(qs) if qs else "")
        res = self.client.call("GET", path, read_timeout=10.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "logs failed"))
        logs = res.get("lines") or []
        if not logs:
            return f"OK no log lines{' for ' + pid if pid else ''}"
        head = f"OK {len(logs)} line(s)" + \
            (f" for {pid}" if pid else "") + \
            (f" matching '{grep}'" if grep else "")
        return "\n".join([head] + list(logs))

    def cmd_models(self, arg: str) -> str:
        """MODELS [skill] — the per-(model, skill) scoreboard: attempts /
        one-shot successes / wins / accumulated $, so an agent can see
        which model does which skill best (and what to stop using)."""
        skill = arg.strip().lower()
        data = self.client.call("GET", "/api/llm/modelstats", read_timeout=10.0)
        rows = [r for r in (data.get("rows") or [])
                if not skill or str(r.get("skill")) == skill]
        if not rows:
            return ("OK no stats yet — models earn them by working "
                    f"({'skill ' + skill if skill else 'any skill'})")
        lines = [f"OK {len(rows)} row(s)" + (f" for skill {skill}" if skill else "")
                 + " — cols: skill model tier attempts oneshots wins $"]
        for r in sorted(rows, key=lambda r: (-(r.get("oneshots") or 0), str(r.get("server_id")))):
            o = r.get("oneshots") or 0
            w = r.get("wins") or 0
            a = r.get("attempts") or 0
            lines.append(f"  {r.get('skill')} | {r.get('server_id')} | {r.get('tier')} | "
                         f"att={a} oneshot={o} win={w} | ${r.get('cost_usd', 0):.4f}"
                         + (f" | rate {r['oneshot_rate']}" if r.get("oneshot_rate") is not None else ""))
        return "\n".join(lines)

    def cmd_toolchains(self, arg: str) -> str:
        """TOOLCHAINS — per-language toolchain availability on THIS OS:
        compiled (compiler present?) and interpreted (interpreter present?).
        OS-aware: the binary probe uses PATH and the install hint matches
        the running platform (apt/snap/npm on Linux, brew on macOS,
        winget on Windows).  A missing toolchain means that language's
        factory projects are skipped at registration on this machine."""
        lang_filter = arg.strip().lower()
        from .languages import toolchain_status_all
        rows = toolchain_status_all()
        if lang_filter:
            rows = [r for r in rows if lang_filter in r["id"]]
        if not rows:
            return "OK no languages matched"
        ok_n = sum(1 for r in rows if r["installed"])
        lines = [f"OK {ok_n}/{len(rows)} toolchains present on {rows[0]['os']} "
                 f"- {'ok: ' + ', '.join(r['id'] for r in rows if r['installed']) if ok_n else 'none'}"
                 f" | missing: " + ", ".join(r['id'] for r in rows if not r['installed'])]
        for r in rows:
            mark = "OK  " if r["installed"] else "MISS"
            bin_or = r["binary"] or (r["hint"] or ("-"))
            lines.append(f"  [{r['kind'][:4]}] {r['id']:12} {mark} {bin_or}")
        return "\n".join(lines)

    def cmd_autofix(self, arg: str) -> str:
        """AUTOFIX [tries <n>] [repair <n|off>] [candidates <n>] — per-run
        compile-loop knobs for the session's project engine: deterministic
        autofix turns before giving up, LLM repair attempts (0/off =
        deterministic only), and how many candidate code blocks from ONE
        generation's reply to try best-first when a build keeps failing
        (default 3; 1 = single-block extraction). No args = show the current
        effective caps."""
        pid = self._need_project()
        tokens = arg.split()
        tries: Optional[int] = None
        repair: Optional[int] = None
        candidates: Optional[int] = None
        for i, t in enumerate(tokens):
            u = t.upper().rstrip(":,")
            if u in ("TRIES", "TURNS") and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                tries = int(tokens[i + 1])
            elif u == "REPAIR" and i + 1 < len(tokens):
                v = tokens[i + 1]
                if v.isdigit():
                    repair = int(v)
                elif v.upper().rstrip(":,") in ("OFF", "NO", "NONE"):
                    repair = 0
                elif v.upper().rstrip(":,") in ("ON", "YES"):
                    repair = None  # keep current/default
            elif u in ("CANDIDATES", "CAND", "BLOCKS") and i + 1 < len(tokens) and tokens[i + 1].isdigit():
                candidates = int(tokens[i + 1])
        body: Dict[str, Any] = {"project_id": pid}
        if tries is not None:
            body["tries"] = tries
        if repair is not None:
            body["repair"] = repair
        if candidates is not None:
            body["candidates"] = candidates
        res = self.client.call("POST", "/api/engine/autofix", body, read_timeout=30.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "autofix settings failed"))
        eff = res.get("effective", {})
        repair_s = "OFF (deterministic only)" if eff.get("repair_max") == 0 \
            else f"{eff.get('repair_max')} LLM repair attempt(s)"
        cand_s = f"candidates {res.get('max_candidates')}"
        return (f"OK {pid} compile loop: autofix turns {eff.get('max_tries')}, "
                f"{repair_s}, {cand_s}")

    def cmd_estimate(self, arg: str) -> str:
        """ESTIMATE <in_tokens> [<out_tokens>]: per-server cost/time for one
        call of that size, ranked by smartness — pick the cheapest that can
        do the job."""
        tokens = arg.split()
        if not tokens or not tokens[0].isdigit():
            raise KaiError("ESTIMATE <in_tokens> [<out_tokens>]")
        tin = int(tokens[0])
        tout = int(tokens[1]) if len(tokens) > 1 and tokens[1].isdigit() else 0
        cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
        servers = (cfg.get("llm") or {}).get("servers", [])
        if not servers:
            return "OK no LLM servers configured"
        tps_map: Dict[str, float] = {}
        try:
            st = self.client.call("GET", "/api/llm/status", read_timeout=10.0)
            for r in st.get("servers") or []:
                if r.get("tps"):
                    tps_map[str(r.get("id"))] = float(r["tps"])
        except KaiError:
            pass
        rows = []
        for s in servers:
            sid = str(s.get("id"))
            tps = tps_map.get(sid, 10.0)
            out_t = tout or max(tin // 2, 1)
            secs = (tin + out_t) / max(tps, 0.1)
            usd = (tin / 1e6) * float(s.get("cost_in", 0) or 0) + (out_t / 1e6) * float(s.get("cost_out", 0) or 0)
            rows.append((s.get("tier") or "small", sid, secs, usd))
        tier_rank = {"tiny": 0, "small": 1, "large": 2}
        rows.sort(key=lambda r: (tier_rank.get(r[0], 1), r[2]))
        lines = [f"OK estimate for {tin} in / {out_t or max(tin // 2, 1)} out tokens (ranked by tier, then time):"]
        for tier, sid, secs, usd in rows:
            lines.append(f"  {sid} tier={tier} ~{secs:.0f}s ${usd:.5f}")
        best = rows[0]
        lines.append(f"CHEAPEST SMART-ENOUGH {best[1]} (tier {best[0]}, ~{best[2]:.0f}s, ${best[3]:.5f})")
        return "\n".join(lines)
    def cmd_baseline(self, arg: str, lines: List[str]) -> str:
        """Stage the starting program: BASELINE [lang] + code lines + END.
        GOAL then uses it as the baseline to improve (no code = the AI
        writes the baseline from scratch).  The staged language is
        remembered and forwarded to the project builder — a staged python
        baseline must never silently become a C project."""
        code = "\n".join(lines)
        if not code.strip():
            raise KaiError("BASELINE needs code lines ending with END")
        self._baseline_code = code
        self._baseline_lang = arg.strip() or None
        return f"OK baseline staged ({len(code)} chars" + (f", lang {self._baseline_lang}" if self._baseline_lang else "") + ") — GOAL <words> next"

    def cmd_goal(self, arg: str) -> str:
        goal = arg.strip()
        if not goal:
            raise KaiError("GOAL <words...> [TEMP] — describe the program the AI must build")
        temp = False
        if goal.rsplit(" ", 1)[-1].strip().upper() == "TEMP":
            goal = goal.rsplit(" ", 1)[0].strip()
            temp = True
        if not goal:
            raise KaiError("GOAL <words...> [TEMP]")
        body: Dict[str, Any] = {"goal": goal}
        if self._baseline_code:
            body["code"] = self._baseline_code
        if self._baseline_lang:
            body["language"] = self._baseline_lang
        res = self.client.call("POST", "/api/projects/suggest", body, read_timeout=3600.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "suggest failed"))
        self._last_spec = res.get("suggested_spec", {})
        self._last_temp = temp
        rounds = (res.get("validation") or {}).get("rounds", 1)
        hint = "review the spec JSON, then ACCEPT <id> (or CREATE <id> <spec-json> to edit it first)"
        return (f"OK validated in {rounds} round(s){' — TEMP: the project lands in temp/ and is wiped at server close/next start' if temp else ''} — {hint}\n"
                + json.dumps(self._last_spec, indent=1))

    def cmd_accept(self, arg: str) -> str:
        pid = arg.strip().lower()
        if not pid:
            raise KaiError("ACCEPT <id> — the project id for the last GOAL result")
        if not self._last_spec:
            raise KaiError("no suggested spec — GOAL first")
        body: Dict[str, Any] = {"id": pid, "spec": self._last_spec}
        if getattr(self, "_last_temp", False):
            body["temp"] = True
        res = self.client.call("POST", "/api/projects", body, read_timeout=60.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "create failed"))
        warns = " ".join(res.get("warnings", []))
        self.project = pid
        return (f"OK created {pid}" + (f" WARNINGS {warns}" if warns else "")
                + (" — TEMP (wiped at server close/next start)" if body.get("temp") else "")
                + " — RUN to start evolving")

    def cmd_create(self, arg: str) -> str:
        pid, _, rest = arg.partition(" ")
        pid = pid.strip().lower()
        if not pid or not rest.strip():
            raise KaiError("CREATE <id> [TEMP] <spec-json>")
        temp = False
        if rest.strip().upper().startswith("TEMP "):
            temp = True
            rest = rest.strip()[5:]
        try:
            spec = json.loads(rest.strip())
        except ValueError as e:
            raise KaiError(f"spec is not valid JSON: {e}") from e
        body: Dict[str, Any] = {"id": pid, "spec": spec}
        if temp:
            body["temp"] = True
        res = self.client.call("POST", "/api/projects", body, read_timeout=60.0)
        if not res.get("ok"):
            raise KaiError(res.get("error", "create failed"))
        warns = " ".join(res.get("warnings", []))
        self.project = pid
        return (f"OK created {pid}" + (f" WARNINGS {warns}" if warns else "")
                + (" — TEMP (wiped at server close/next start)" if temp else ""))

    def cmd_export(self, arg: str) -> str:
        """EXPORT <project-id> [to <path>] | EXPORT SET <set-id> [to <path>]
        — pull a .kaisen.zip bundle down to a local file (default: the
        KAISEN folder's exports/)."""
        tokens = arg.split()
        is_set = bool(tokens) and tokens[0].upper() in ("SET", "GROUP")
        if is_set:
            tokens = tokens[1:]
        if not tokens:
            raise KaiError("EXPORT <project-id> | EXPORT SET <set-id> [to <path>]")
        ident = tokens[0].strip().lower()
        to = " ".join(tokens[2:]) if len(tokens) >= 3 and tokens[1].lower() == "to" else None
        path = f"/api/sets/{ident}/export" if is_set else f"/api/projects/{ident}/export"
        data, fname = self.client.download(path)
        default_name = fname or (f"{ident}.kaisen-set.zip" if is_set else f"{ident}.kaisen.zip")
        dest = Path(to).expanduser() if to else REPO_ROOT / "exports" / default_name
        if dest.is_dir():
            dest = dest / default_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return (f"OK exported {len(data)} bytes -> {dest}\n"
                f"Move it anywhere:  curl -T \"{dest}\" http://<host>:<port>/api/import\n"
                f"Or right here:     IMPORT {dest}")

    def cmd_import(self, arg: str) -> str:
        """IMPORT <path.kaisen.zip> — import a bundle; kind auto-detected,
        colliding ids renamed, nothing ever overwritten."""
        raw = arg.strip().strip('"\'')
        if not raw:
            raise KaiError("IMPORT <path to a .kaisen.zip>")
        src = Path(raw).expanduser()
        if not src.is_file():
            raise KaiError(f"no such file: {src}")
        res = self.client.upload("/api/import", src.read_bytes())
        if not res.get("ok"):
            raise KaiError(res.get("error", "import failed"))
        projects = res.get("projects") or {}
        n = len(projects)
        head = f"OK imported {res.get('kind', 'bundle')} '{res.get('name', '')}'"
        smap = res.get("set")
        if smap:
            _old, new_sid = next(iter(smap.items()))
            head += f" — set -> {new_sid}"
        head += f" ({n} project{'s' if n != 1 else ''})"
        lines = [head]
        for old, new in projects.items():
            if old != new:
                lines.append(f"  renamed: {old} -> {new}")
        return "\n".join(lines)

    def cmd_factory(self, arg: str) -> str:
        """Generate algorithm × language projects (factory self-checks each
        before registering): FACTORY [ALGOS a,b] [LANGS c,python,rust,go]
        [CASES n] [BUILD_TIMEOUT sec] [CASE_TIMEOUT sec] [FORCE]. Timeouts
        default to per-language empirical values (see factory.LANG_*_TIMEOUT);
        the hard caps are 2 min build / 10 min execution."""
        from . import factory as FA
        tokens = arg.split()
        algos: Optional[List[str]] = None
        langs: Optional[List[str]] = None
        n_cases = 200
        force = False
        build_timeout: Optional[float] = None
        case_timeout: Optional[float] = None
        i = 0
        while i < len(tokens):
            u = tokens[i].upper().rstrip(":,")
            if u == "ALGOS" and i + 1 < len(tokens):
                algos = [a.strip().lower() for a in tokens[i + 1].split(",") if a.strip()]
                i += 2
            elif u == "LANGS" and i + 1 < len(tokens):
                langs = [l.strip().lower() for l in tokens[i + 1].split(",") if l.strip()]
                i += 2
            elif u == "CASES" and i + 1 < len(tokens):
                try:
                    n_cases = max(10, int(tokens[i + 1]))
                except ValueError as e:
                    raise KaiError("CASES needs an integer") from e
            elif u == "BUILD_TIMEOUT" and i + 1 < len(tokens):
                try:
                    build_timeout = min(120.0, max(5.0, float(tokens[i + 1])))
                except ValueError as e:
                    raise KaiError("BUILD_TIMEOUT needs a number of seconds") from e
                i += 2
            elif u == "CASE_TIMEOUT" and i + 1 < len(tokens):
                try:
                    case_timeout = min(600.0, max(1.0, float(tokens[i + 1])))
                except ValueError as e:
                    raise KaiError("CASE_TIMEOUT needs a number of seconds") from e
                i += 2
            elif u == "FORCE":
                # Re-provision existing projects (DELETE + recreate) so a
                # factory fix reaches already-registered specs. Without it,
                # existing projects are skipped and keep their old contract.
                force = True
                i += 1
            else:
                raise KaiError("FACTORY [ALGOS a,b] [LANGS c,python,rust,go] "
                               "[CASES n] [BUILD_TIMEOUT sec] [CASE_TIMEOUT sec] [FORCE]")
        # No explicit flag? Fall back to the config's factory section
        # (settable from the GUI settings panel); else per-language table.
        if build_timeout is None or case_timeout is None:
            try:
                cfg = self.client.call("GET", "/api/config", read_timeout=10.0)
                fcfg = (cfg or {}).get("factory") or {}
                if build_timeout is None and isinstance(fcfg.get("build_timeout"), (int, float)):
                    build_timeout = min(120.0, max(5.0, float(fcfg["build_timeout"])))
                if case_timeout is None and isinstance(fcfg.get("case_timeout"), (int, float)):
                    case_timeout = min(600.0, max(1.0, float(fcfg["case_timeout"])))
            except Exception:
                pass  # config unreachable — per-language empirical defaults
        report = FA.create_all(algo_keys=algos, langs=langs, n_cases=n_cases,
                               build_timeout=build_timeout,
                               case_timeout=case_timeout)
        existing = set()
        try:
            lst = self.client.call("GET", "/api/projects", read_timeout=15.0)
            for p in (lst.get("projects") or []):
                existing.add(str(p.get("id", "")).lower())
        except Exception:
            pass
        created: List[str] = []
        skipped: List[str] = []
        reprovisioned: List[str] = []
        failed: List[str] = []
        no_toolchain: set = set()
        for row in report:
            pid = row["id"]
            if not row["ok"]:
                if str(row["error"]).startswith(FA.NO_TOOLCHAIN):
                    no_toolchain.add(str(pid).rsplit("-", 1)[-1])
                    continue
                failed.append(f"{pid}: {row['error'][:120]}")
                continue
            if pid in existing:
                if not force:
                    skipped.append(pid)
                    continue
                try:
                    self.client.call("DELETE", f"/api/projects/{pid}",
                                     read_timeout=60.0)
                except Exception:
                    pass  # already gone — proceed to recreate
                reprovisioned.append(pid)
            # NOTE: the server reads bundled files from INSIDE the spec
            # (spec["files"]) — a top-level "files" key is silently dropped.
            res = self.client.call(
                "POST", "/api/projects",
                {"id": pid, "spec": {**row["spec"], "files": row["files"]}},
                read_timeout=180.0,
            )
            if res.get("ok"):
                warns = res.get("warnings") or []
                tag = f" [warns: {'; '.join(warns)[:120]}]" if warns else ""
                if pid in reprovisioned:
                    reprovisioned[reprovisioned.index(pid)] = pid + tag
                else:
                    created.append(pid + tag)
            else:
                failed.append(f"{pid}: {str(res.get('error', 'create failed'))[:120]}")
        lines = [f"OK factory: {len(created)} created, "
                 f"{len(reprovisioned)} re-provisioned, "
                 f"{len(skipped)} skipped (existing), {len(failed)} failed, "
                 f"{len(no_toolchain)} lang(s) without toolchain"]
        if reprovisioned:
            lines.append("REPROVISIONED " + " ".join(reprovisioned))
        if skipped:
            lines.append("SKIPPED " + " ".join(skipped))
        if no_toolchain:
            lines.append("NO TOOLCHAIN (skipped): " + " ".join(sorted(no_toolchain)))
        for f in failed[:20]:
            lines.append(f"FAIL {f}")
        return "\n".join(lines)

    def dispatch(self, line: str, code_lines: Optional[List[str]] = None) -> str:
        word, rest = _split(line)
        cmd = _ALIAS_INDEX.get(word)
        if cmd is None:
            return f"ERR unknown command '{word}' — HELP for the reference"
        try:
            if cmd == "HELP":
                return "OK\n" + HELP_TEXT
            if cmd == "QUIT":
                return "OK bye"
            if cmd == "PROJECT":
                return self.cmd_project(rest)
            if cmd == "STATUS":
                return self.cmd_status(rest)
            if cmd == "MODELS":
                return self.cmd_models(rest)
            if cmd == "TOOLCHAINS":
                return self.cmd_toolchains(rest)
            if cmd == "AUTOFIX":
                return self.cmd_autofix(rest)
            if cmd == "SPEC":
                return self.cmd_spec(rest)
            if cmd == "RUN":
                return self.cmd_run(rest)
            if cmd == "SCORE":
                return self.cmd_score(rest)
            if cmd == "FUZZY":
                return self.cmd_fuzzy(rest)
            if cmd == "WAIT":
                return self.cmd_wait(rest)
            if cmd == "BUDGET":
                return self.cmd_budget(rest)
            if cmd == "WORKERS":
                return self.cmd_workers(rest)
            if cmd == "TELEGRAM":
                return self.cmd_telegram(rest)
            if cmd == "SUCCESS":
                return self.cmd_success(rest, code_lines or [])
            if cmd == "PAUSE":
                return self.cmd_pause(rest)
            if cmd == "RESUME":
                return self.cmd_resume(rest)
            if cmd == "STOP":
                return self.cmd_stop(rest)
            if cmd == "BEST":
                return self.cmd_best(rest)
            if cmd == "GEN":
                return self.cmd_gen(rest)
            if cmd == "SMOKE":
                return self.cmd_smoke(rest)
            if cmd == "CANDIDATE":
                return self.cmd_candidate(rest, code_lines or [])
            if cmd == "BASELINE":
                return self.cmd_baseline(rest, code_lines or [])
            if cmd == "SNAPSHOT":
                return self.cmd_snapshot(rest)
            if cmd == "SERVERS":
                return self.cmd_servers(rest)
            if cmd == "SETS":
                return self.cmd_sets(rest)
            if cmd == "HASHTAGS":
                return self.cmd_hashtags(rest)
            if cmd == "LOGS":
                return self.cmd_logs(rest)
            if cmd == "MODELCHECK":
                return self.cmd_modelcheck(rest)
            if cmd == "GOAL":
                return self.cmd_goal(rest)
            if cmd == "ESTIMATE":
                return self.cmd_estimate(rest)
            if cmd == "ACCEPT":
                return self.cmd_accept(rest)
            if cmd == "CREATE":
                return self.cmd_create(rest)
            if cmd == "EXPORT":
                return self.cmd_export(rest)
            if cmd == "IMPORT":
                return self.cmd_import(rest)
            if cmd == "FACTORY":
                return self.cmd_factory(rest)
            return f"ERR unimplemented command '{cmd}'"
        except KaiError as e:
            return f"ERR {e}"
        except Exception as e:  # never crash the session on a command bug
            return f"ERR {type(e).__name__}: {e}"


def _wants_block(line: str) -> bool:
    """Does this line open a multi-line block that ends with END?

    CANDIDATE/BASELINE always do.  SUCCESS does ONLY for a bare `MESSAGE`:
    `SUCCESS MESSAGE <text>` is a one-line message, and it must not swallow
    the commands that follow it.
    """
    word, rest = _split(line)
    cmd = _ALIAS_INDEX.get(word)
    if cmd in ("CANDIDATE", "BASELINE"):
        return True
    if cmd == "SUCCESS":
        return " ".join(rest.split()).upper() == "MESSAGE"
    return False


def run_lines(session: KaiSession, lines: List[str]) -> str:
    """Execute a list of command lines, gathering CANDIDATE blocks.

    Returns the concatenated replies, one block per command."""
    out: List[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip("\r\n")
        if _wants_block(line):
            code: List[str] = []
            i += 1
            while i < len(lines) and lines[i].strip() != "END":
                code.append(lines[i].rstrip("\r\n"))
                i += 1
            i += 1  # skip END
            out.append(session.dispatch(line, code_lines=code))
        else:
            out.append(session.dispatch(line))
            i += 1
    return "\n".join(out)


# ---------------------------------------------------------------------------
# transports
# ---------------------------------------------------------------------------


def serve_stdio(host: str, port: int, auto_start: bool = True) -> None:
    """stdio transport: one command per line; CANDIDATE/BASELINE blocks end with END."""
    client = connect(host, port, auto_start=auto_start)
    session = KaiSession(client)
    for raw in sys.stdin:
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        word, _ = _split(line)
        if _wants_block(line):
            code: List[str] = []
            for raw2 in sys.stdin:
                line2 = raw2.rstrip("\r\n")
                if line2.strip() == "END":
                    break
                code.append(line2)
            reply = session.dispatch(line, code_lines=code)
        else:
            reply = session.dispatch(line)
        sys.stdout.write(reply + "\n")
        sys.stdout.flush()
        if _ALIAS_INDEX.get(word) == "QUIT":
            break


def handle_text(text: str, host: str = "127.0.0.1", port: int = 8910,
                auto_start: bool = False, session: Optional[KaiSession] = None) -> str:
    """HTTP transport: whole body as command lines.  `session` (when given)
    carries the caller's sticky session — the dashboard passes one so PROJECT
    selection persists across requests; stdio clients keep their own."""
    client = connect(host, port, auto_start=auto_start)
    sess = session or KaiSession(client)
    return run_lines(sess, text.splitlines())


def main(host: Optional[str] = None, port: Optional[int] = None) -> None:
    host = host or os.environ.get("KAISEN_KAI_HOST", "127.0.0.1")
    port = int(port or os.environ.get("KAISEN_KAI_PORT", 8910))
    auto_start = os.environ.get("KAISEN_KAI_NO_AUTOSTART") != "1"
    try:
        serve_stdio(host, port, auto_start=auto_start)
    except BrokenPipeError:
        pass
    except KeyboardInterrupt:
        pass
    except KaiError as e:
        print(f"ERR {e}")


if __name__ == "__main__":
    main()
