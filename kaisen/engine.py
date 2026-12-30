# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
# Licensed under the MIT License; see LICENSE.
"""ProjectEngine — runs one project's evolution loop in the main process.

Flow per generation:
  producer thread(s): champion code + memory -> prompt -> LLM -> extract
                      code -> safety scan -> dedup -> write runs/gen_N/ ->
                      submit job to WorkerPool
  worker process:     build -> verify* -> score* (guardrailed)
  main process:       parse result -> compute fitness -> select (hysteresis)
                      -> update champion/state -> results store -> notify

Also owns: baseline bootstrap, custom-code queue, live worker control,
paused/stop flags, periodic deepwork + lessons (spec-driven).
"""

from __future__ import annotations

import collections
import difflib
import json
import os
import random
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import skills as skills_mod
from . import goals as goals_mod
from .llm import GenerationCancelled, ModelOrchestrator, ServerError
from .memory import ProjectMemory
from .projects import Project, ProjectRegistry
from .scores import evaluate_score_type, metric_goodness
from .languages import ext_from_lang, fence_from_lang
from .state import ProjectState
from .telegram import pin_message, send_file, send_message
from .util import file_sha256, fmt_num, load_json, save_json

# Outcomes worth putting in the hashtag pool. Valid candidates are
# re-evaluated by each sibling project under its own constraints/goal;
# build/verify/score failures are inherited (same code identity + harness,
# so re-running them would only burn workers). `constraint_violated` is
# deliberately EVALUATED by siblings: constraints differ per project.
_SHARED_VALID_OUTCOMES = {"ok", "valid", "NEW_BEST", "baseline_reeval",
                          "constraint_violated"}
_SHARED_FAIL_OUTCOMES = {"build_fail", "verify_fail", "score_fail",
                         "no_score", "protected_data_modified"}
_SHARED_PUBLISH_OUTCOMES = _SHARED_VALID_OUTCOMES | _SHARED_FAIL_OUTCOMES

# Engine states: the system's ACTUAL state (shown in the status pill).
STATE_STOPPED = "stopped"    # hard stop: nothing runs until play
STATE_STOPPING = "stopping"  # stop requested: cancelling in-flight work
STATE_RUNNING = "running"    # generating freely
STATE_JOINING = "joining"    # dedupe/backfill phase while joining a hashtag group
STATE_PAUSING = "pausing"    # pause requested: drain in-flight, then paused
STATE_PAUSED = "paused"      # drained, stays stopped until play

_SESSION_MAX_TEXT = 120_000   # keep the streaming tail, drop the head
_SESSION_KEEP_DONE = 10       # completed sessions retained in the live view
_SESSION_KEEP_SECS = 600.0    # completed sessions older than this are pruned


def _skill_enabled(spec: Dict[str, Any], name: str, flag: str = "enabled") -> bool:
    """Read a `skills.<name>` flag.  The three accepted shapes are a bare
    bool (``"lessons": false``) and a config dict (``{"enabled": true}``) —
    code that assumed the dict form crashed the champion path with
    `'bool' object has no attribute 'get'` for spec-legal bools."""
    val = (spec.get("skills") or {}).get(name)
    if isinstance(val, dict):
        return bool(val.get(flag))
    return bool(val)


def count_changed_lines(base: str, cand: str) -> int:
    """Count how many lines a candidate touches vs the baseline.

    Line-level diff (difflib).  A "changed" line is one removed, one
    added, or — for a replaced run — the larger of removed/added, so a
    single-line edit (swap one line for one line) counts as 1, not 2.
    Used by the one-change diff guard (P1.13)."""
    if base == cand:
        return 0
    sm = difflib.SequenceMatcher(a=base.splitlines(), b=cand.splitlines())
    changed = 0
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op == "replace":
            changed += max(a1 - a0, b1 - b0)
        elif op == "delete":
            changed += a1 - a0
        elif op == "insert":
            changed += b1 - b0
    return changed


class _CancelFlag:
    """Event-like cancellation view combining engine/pipeline stop flags.

    A producer waiting for an LLM slot has no Session yet, so engine stop,
    pipeline retirement and session cancellation must all be able to wake
    and cancel that wait.  Only is_set()/set() are used by the pool and
    SessionHub.
    """

    def __init__(self, *events):
        self._events = [e for e in events if e is not None]
        self._local = threading.Event()

    def is_set(self) -> bool:
        return self._local.is_set() or any(e.is_set() for e in self._events)

    def set(self) -> None:
        self._local.set()


class Session:
    """One live LLM generation: prompt + code streaming in, status."""

    def __init__(self, sid: int, kind: str, gen: int, prompt: str):
        self.id = sid
        self.kind = kind
        self.gen = gen
        self.prompt = prompt
        self.text = ""
        # Length of the LEADING run of thinking characters in `text` — the
        # model's reasoning, which the live view renders gray.  A thinking
        # model emits its plan first and closes it with a marker; everything
        # before that marker is thinking, whatever channel it arrived on.
        self.reasoning_len = 0
        self._think_closed = False
        self.status = "generating"          # generating | done | error
        self.server_id: Optional[str] = None
        self.error = ""
        self.started_at = time.time()
        self.finished_at: Optional[float] = None
        self.waiting = False
        self.cancel = threading.Event()
        # WHY the cancel was raised ("stopped" / "endpoint deactivated"):
        # the history line must tell the operator what happened, and a chat
        # killed by a pool edit must not read like one killed by Stop.
        self.cancel_reason = ""
        self._tokens = 0
        self.tps = 0.0
        # Recent (time, cumulative-tokens) samples — the TPS is measured over
        # a short WINDOW, not since the session started: a wall-clock average
        # ramps up from zero (the old max(1.0, elapsed) floor reported ~1 tps
        # then 6, 13, 20 on the way to the real rate) and it is plain wrong
        # for a short generation (40 tokens in 0.5s read as 40 tok/s instead
        # of 80).  The window answers "how fast is it going RIGHT NOW".
        self._samples: collections.deque = collections.deque(maxlen=512)
        self._window = 3.0
        # First token arrival — the reference point for the REAL decode
        # rate.  tps measured from session creation used to include the
        # queue wait and prefill, so the pill showed "random" numbers that
        # depended on how long the pipeline waited for a free slot instead
        # of how fast the model actually generates.
        self._first_token_at: Optional[float] = None
        # True once the first token has streamed in.  Before that the GUI
        # should show "prefilling/queued, Ns" rather than an empty chat
        # box — a slow prefill is the classic "looks dead but is working"
        # field bug (single-slot llama server, huge prompt, minutes before
        # the first token).
        self._streaming = False

    @property
    def prefill(self) -> bool:
        """Started, but no token has arrived yet (still prefill/queued)."""
        return self.status == "generating" and self._tokens == 0

    def push(self, token: str, count: int = 1, reasoning: bool = False) -> None:
        if reasoning:
            # The server separated the channel (delta.reasoning_content):
            # it belongs to the leading thinking run.
            if self.reasoning_len == len(self.text):
                self.reasoning_len += len(token)
        elif not self._think_closed and "</think>" in token:
            # Inline channel (llama.cpp reasoning_format=none, the default):
            # the plan arrives in `content` and only its END marks it.  The
            # marker closes the thinking run retroactively — the same rule
            # strip_reasoning applies to the text the pipeline consumes, which
            # also splits on the FIRST close marker.  The marker itself is
            # part of the plan (it must not show up in the answer), so the
            # gray run ends after it.
            self.reasoning_len = (len(self.text) + token.index("</think>")
                                  + len("</think>"))
            self._think_closed = True
        self.text += token
        self._streaming = True
        if len(self.text) > _SESSION_MAX_TEXT:
            trimmed = len(self.text) - _SESSION_MAX_TEXT
            self.text = self.text[-_SESSION_MAX_TEXT:]
            self.reasoning_len = max(0, self.reasoning_len - trimmed)
        self.reasoning_len = min(self.reasoning_len, len(self.text))
        self._tokens += int(count)
        now = time.time()
        if self._first_token_at is None:
            self._first_token_at = now
        # REAL decode rate: tokens / time since the FIRST token.  The queue
        # wait and the prefill are not part of the generation's speed.  The
        # denominator floor keeps the first-token instant from spiking.
        self._samples.append((now, self._tokens))
        self.tps = self._windowed_tps(now)

    def _windowed_tps(self, now: float, window: float | None = None) -> float:
        """Decode rate over the last `window` seconds.  Needs a couple of
        samples to mean anything; before that it falls back to the honest
        since-first-token rate with a 0.5 s floor (no spike, no ramp)."""
        win = self._window if window is None else window
        while len(self._samples) > 2 and now - self._samples[0][0] > win:
            self._samples.popleft()
        if len(self._samples) >= 2:
            t0, n0 = self._samples[0]
            dt = now - t0
            if dt >= 0.2 and self._tokens > n0:
                return (self._tokens - n0) / dt
        # Not enough signal yet (first token, or a sub-0.2 s window): report
        # 0.0 — "not measured yet" beats a made-up number that the pill would
        # show as the model's speed.
        return 0.0

    def finish(self, server_id: Optional[str] = None, error: str = "") -> None:
        self.server_id = server_id
        self.finished_at = time.time()
        if error:
            self.status = "error"
            self.error = error
        else:
            self.status = "done"

    def snapshot(self, text_tail: int = 40_000, prompt_tail: int = 4000) -> Dict[str, Any]:
        start = max(0, len(self.text) - text_tail)
        return {
            "id": self.id,
            "kind": self.kind,
            "gen": self.gen,
            "status": self.status,
            "server_id": self.server_id,
            "error": self.error[-400:],
            "text": self.text[start:],
            # Where the thinking stops and the answer starts, in THIS payload
            # (the text above is a tail, so the split is rebased).
            "reasoning_len": max(0, min(self.reasoning_len, len(self.text)) - start),
            "prompt": self.prompt[-prompt_tail:],
            "tps": round(self.tps, 1),
            "waiting": self.waiting,
            "prefill": self.prefill,
            "finished_at": self.finished_at,
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1),
        }


class SessionHub:
    """Registry of live LLM sessions (the "Live" window source)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: List[Session] = []
        self._next_id = 0

    def begin(self, kind: str, gen: int, prompt: str) -> Session:
        with self._lock:
            s = Session(self._next_id, kind, gen, prompt)
            self._next_id += 1
            self._sessions.append(s)
            return s

    def iter_active(self) -> List[Session]:
        with self._lock:
            return [s for s in self._sessions if s.status == "generating"]

    def active_by_server(self) -> Dict[str, float]:
        """server_id -> fastest active session tps (for the pill's per-LLM
        stats; cheap — no text payload)."""
        with self._lock:
            out: Dict[str, float] = {}
            for s in self._sessions:
                if s.status == "generating" and s.server_id:
                    out[s.server_id] = max(out.get(s.server_id, 0.0), s.tps)
            return out

    def active_counts(self) -> Dict[str, int]:
        """server_id -> number of ACTIVE sessions on that endpoint."""
        with self._lock:
            out: Dict[str, int] = {}
            for s in self._sessions:
                if s.status == "generating" and s.server_id:
                    out[s.server_id] = out.get(s.server_id, 0) + 1
            return out

    def aggregate_tps(self) -> float:
        """Sum of all active session TPS (the pill's aggregate)."""
        with self._lock:
            return sum(s.tps for s in self._sessions if s.status == "generating")

    def cancel_all(self, reason: str = "stopped") -> None:
        for s in self.iter_active():
            if not s.cancel_reason:
                s.cancel_reason = reason
            s.cancel.set()

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            now = time.time()
            active = [s for s in self._sessions if s.status == "generating"]
            done = [s for s in self._sessions if s.status != "generating"]
            keep = done[-_SESSION_KEEP_DONE:]
            # prune sessions older than the retention window
            kept = [s for s in keep if s.finished_at is None or (now - s.finished_at) < _SESSION_KEEP_SECS]
            self._sessions = active + kept
            # Number each endpoint's sessions by start order (#1, #2, ...)
            # so concurrent chats on one LLM are distinguishable.
            slots: Dict[str, int] = {}
            out: List[Dict[str, Any]] = []
            for s in active + kept:
                d = s.snapshot()
                if s.server_id:
                    n = slots.get(s.server_id, 0) + 1
                    slots[s.server_id] = n
                    d["slot"] = n
                out.append(d)
            return out


class EngineEvent:
    """Callbacks for the GUI server."""
    def __init__(self) -> None:
        self.on_state: Optional[Callable[[str], None]] = None   # project_id -> state changed
        self.on_worker: Optional[Callable[[Dict[str, Any]], None]] = None
        self.on_log: Optional[Callable[[str], None]] = None


class ProjectEngine:
    def __init__(
        self,
        project: Project,
        orchestrator: Optional[ModelOrchestrator] = None,
        registry: Optional[ProjectRegistry] = None,
        worker_count: int = 4,
        events: Optional[EngineEvent] = None,
    ):
        from .llm import get_orchestrator
        from .workers import get_worker_pool
        from .projects import ProjectRegistry as _Reg
        self.project = project
        self._code_ext = ext_from_lang(self.project.spec.get("language", "c"))
        self._code_lang = str(self.project.spec.get("language", "c"))
        self._code_fence = fence_from_lang(self._code_lang)
        self.orchestrator = orchestrator or get_orchestrator()
        self.registry = registry or _Reg()
        self.events = events or EngineEvent()
        self.state = ProjectState(project)
        self.memory = ProjectMemory(project, self.state)
        self.results = skills_mod.ResultsStore(project.path)
        # The worker pool is process-wide SHARED (like the orchestrator):
        # N projects submit to one FIFO queue drained by a fixed worker
        # count — never N×workers.  This engine registers its handlers on
        # start() and unregisters on stop().
        self.pool = get_worker_pool()
        # Optional candidate sharing: registry owns one pool shared by all
        # projects.  Projects without hashtags never touch it.
        self.shared_pool = getattr(self.registry, "shared_pool", None)
        # Reentrant: seen-hash + shared-pool mutations nest (take -> save,
        # backfill -> mark, inherit -> seen) and must serialize against local
        # _dedup_check writes so concurrent producers never lose hashes.
        self._shared_lock = threading.RLock()
        self._backfill_lock = threading.Lock()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._state = STATE_STOPPED
        # Non-empty when start() was refused (e.g. missing toolchain) —
        # surfaced via snapshot()/API so the UI can show WHY it won't run.
        self._startup_error = ""
        self._active_generations = 0  # producers inside LLM request -> submit
        self._running = False
        self._producer_threads: List[Any] = []
        self._pump_thread: Optional[threading.Thread] = None
        self._in_flight: Dict[int, Dict[str, Any]] = {}
        self._gen_server: Dict[int, str] = {}
        self._repair_server: Dict[int, str] = {}
        # Bounded compile loop: per-generation LLM repair attempt counter.
        # Cap = engine override (KAI AUTOFIX) > config autofix.llm_repair_max.
        self._llm_repair_count: Dict[int, int] = {}
        self._autofix_settings: Dict[str, Optional[int]] = {
            "max_tries": None, "repair_max": None}
        # Candidate fallback: when a generation's LLM reply contains several
        # code blocks, try the LATEST first; if the build fails after the
        # deterministic autofix is exhausted, fall back to the previous
        # block, up to `_max_candidates` (default 3).  Recovers generations a
        # single-block extraction throws away.  Config + KAI editable.
        try:
            self._max_candidates: int = max(
                1, int((self.orchestrator.cfg.data.get("autofix") or {}).get("max_candidates", 3)))
        except (TypeError, ValueError):
            self._max_candidates = 3
        self._candidate_queue: Dict[int, List[str]] = {}
        # Durable journal of submitted pipeline jobs.  Jobs are removed only
        # after their result has been applied; a server crash/restart reloads
        # the journal and re-submits every still-untested candidate instead
        # of leaving it stranded in a runs/gen_* directory.
        self._pending_file = self.project.path / "pending_jobs.json"
        self._pending_lock = threading.Lock()
        self._pending_jobs: Dict[str, Dict[str, Any]] = {}
        self._restore_thread: Optional[threading.Thread] = None
        self._load_pending_jobs()
        self._last_log: List[Dict[str, Any]] = []
        self._custom_queue: List[Dict[str, Any]] = []
        self._deepwork_last = 0
        # One baseline re-evaluation is queued per baseline_source change;
        # this latch prevents re-queueing every generation while it runs.
        self._baseline_reeval_pending = False
        self._worker_count = worker_count
        self._parallel_gens = 1
        self._auto_gens = False
        # OPTIONAL per-project pool knobs (project spec engine.max_parallel /
        # engine.reserve).  Defaults: no cap, no reservation — the pool is
        # shared and generations rotate between projects.
        self._max_parallel: int | None = project.max_parallel
        self._reserve: bool = project.reserve
        # OPTIONAL worker knobs (project spec engine.max_workers /
        # engine.reserve_workers) — the worker-side twins of the two above.
        self._max_workers: int | None = project.max_workers
        self._reserve_workers: int | None = project.reserve_workers
        # Opt-in fuzzy prompt basis: when > 0, each generation's prompt is
        # seeded with a RANDOM one of the top N scored iterations instead of
        # the champion (default 0 = champion always — the safe behavior).
        self._fuzzy_top_n = 0
        self.sessions = SessionHub()
        self.prompt_override: Optional[str] = None
        self.prompt_override_active = False

    # ======================================================================
    # lifecycle
    # ======================================================================

    @property
    def engine_state(self) -> str:
        with self._lock:
            return self._state

    @property
    def is_generating(self) -> bool:
        """True while any generation work is in progress (LLM stream,
        producer mid-cycle, or worker evaluation).  Stays true during the
        pause drain so the pill keeps the green 'generating' until done."""
        with self._lock:
            if self._active_generations > 0 or self._in_flight:
                return True
        return bool(self.sessions.iter_active())

    def _set_state(self, st: str) -> None:
        with self._lock:
            prev = self._state
            self._state = st
        if prev != st:
            self._log(f"engine state: {prev} -> {st}")
            self.state.data["llm_paused"] = st in (STATE_PAUSING, STATE_PAUSED)
            self.state.save()
            self._emit_state()

    def start(self, parallel_gens: int = 1, paused: bool = False) -> None:
        """Start the engine.  `paused=True` boots the worker pool, pump
        and baseline evaluation but spawns NO producers — nothing
        generates until the user presses play."""
        if self.engine_state in (STATE_RUNNING, STATE_JOINING):
            return
        self._stop.clear()
        self._refresh_spec()
        if not self._preflight_toolchain():
            return  # stays stopped; error surfaced via snapshot/API/UI
        self._set_state(STATE_PAUSED if paused else STATE_RUNNING)
        self._running = True
        self.project.ensure_dirs()
        self.state.data["active"] = True
        self.state.data["started_at"] = self.state.data.get("started_at") or time.time()
        self.state.save()
        # Hashtag joins are retroactive: publish already-valid historical
        # candidates so sibling projects can evaluate them under their own
        # constraints/goals too (not only candidates generated from now on).
        try:
            self.backfill_shared_candidates()
        except Exception as e:
            self._log(f"shared backfill skipped: {e}")
        self._load_pending_jobs()
        self._prune_pending_jobs()
        self._check_baseline_source()
        self._bootstrap_baseline()
        # Route THIS project's results/progress to this engine's handlers.
        # The pool is shared: registering is per-project, never exclusive.
        self.pool.register(self.project.id, self._on_result, self._on_progress,
                           max_workers=self._max_workers,
                           reserve_workers=self._reserve_workers)
        # Shared pool sizing: ensure AT LEAST this engine's requested count
        # (pool.start only grows; other projects' requests don't multiply).
        self.pool.start(self._worker_count)
        if self._pump_thread is None or not self._pump_thread.is_alive():
            self._pump_thread = threading.Thread(target=self._pump_loop, daemon=True)
            self._pump_thread.start()
        try:
            pg = int(parallel_gens)
        except (TypeError, ValueError):
            pg = 0
        auto_gens = pg <= 0
        if auto_gens:
            # AUTO: enough pipelines to fill every configured LLM slot;
            # the orchestrator's fair queue shares them equally among
            # running projects.
            pg = self.orchestrator.configured_parallel_capacity()
        self._parallel_gens = max(1, pg)
        self._auto_gens = auto_gens
        # Re-read the optional share knobs (a spec edit applies on restart).
        self._max_parallel = self.project.max_parallel
        self._reserve = self.project.reserve
        self._max_workers = self.project.max_workers
        self._reserve_workers = self.project.reserve_workers
        if paused:
            self.orchestrator.unregister_engine(self.project.id)
        else:
            self.orchestrator.register_engine(self.project.id, auto=auto_gens)
        if not paused:
            self._start_pending_restore_async()
            self._ensure_producers(self._parallel_gens)
        self._log("engine started (paused — press play)" if paused else "engine started")

    def _ensure_producers(self, n: int) -> None:
        # Prune dead threads, then top up to n.  Each producer carries its
        # own stop event so `set_parallel_gens` can retire individual pipelines, and
        # its OWN pipeline id — list position is NOT the id (a middle thread
        # dying would compress the list and make position != id, silently
        # colliding two live pipelines on one cap-fill reservation key).
        alive = [r for r in self._producer_threads if r[0] and r[0].is_alive()]
        next_pid = max((r[2] for r in alive), default=-1) + 1
        for _ in range(len(alive), n):
            ev = threading.Event()
            pid = next_pid
            next_pid += 1
            t = threading.Thread(target=self._producer_loop, args=(pid, ev),
                                 daemon=True, name=f"producer-{pid}")
            t.start()
            alive.append((t, ev, pid))
        self._producer_threads = alive

    def set_parallel_gens(self, n: int) -> int:
        """Set this project's maximum concurrent LLM SLOTS at runtime.

        This is a slot/concurrency cap, NOT a generation queue: it sizes the
        number of slot-waiting pipelines (producers).  No generation number,
        prompt, or session exists until a slot is granted; then the prompt is
        built from the CURRENT champion and sent immediately.  Lowering the
        cap is graceful: already-running generations continue to completion;
        retired pipelines only stop waiting for / starting new work, and the
        extra producers exit after their current generation.  `0` = auto
        (total configured LLM slot capacity).  Returns the effective count."""
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = 0
        auto_gens = n <= 0
        if auto_gens:
            n = self.orchestrator.configured_parallel_capacity()
        n = max(1, n)
        self._auto_gens = auto_gens
        self.orchestrator.register_engine(self.project.id, auto=auto_gens)
        self._ensure_producers(n)
        retired: List[int] = []
        while len(self._producer_threads) > n:
            _t, ev, pid = self._producer_threads.pop()
            ev.set()
            retired.append(pid)
        self._parallel_gens = n
        # Retired pipelines no longer exist: their endpoint reservations go
        # back to the pool (the remaining pipelines keep theirs).
        if retired:
            try:
                for pid in retired:
                    self.orchestrator.release_pipeline_slot(
                        self.project.id, pid)
            except Exception:
                pass
        self._log(f"parallel generation pipelines: {n}")
        return n

    def set_share(self, max_parallel: Any = None,
                  reserve: bool | None = None) -> Dict[str, Any]:
        """Runtime knobs for how this project uses the SHARED pool.
        `max_parallel` = the most generations of this project in flight at
        once (None/0 = no cap: it may take every free slot); `reserve` =
        hold this project's endpoints across generations (default false:
        the pool is always shared).  Returns the effective values."""
        if max_parallel is not None:
            try:
                n = int(max_parallel)
            except (TypeError, ValueError):
                n = 0
            self._max_parallel = n if n > 0 else None
        if reserve is not None:
            self._reserve = bool(reserve)
        self._log(f"pool share: {self._max_parallel or 'no cap'} parallel "
                  f"generations, "
                  f"{'endpoints reserved' if self._reserve else 'shared pool'}")
        return {"max_parallel": self._max_parallel, "reserve": self._reserve}

    def set_worker_share(self, max_workers: Any = None,
                         reserve_workers: Any = None) -> Dict[str, Any]:
        """Runtime knobs for how this project uses the SHARED worker pool.
        `max_workers` = the most jobs this project may have outstanding at
        once (None/0 = no cap); `reserve_workers` = jobs GUARANTEED to this
        project, served without waiting for its turn in the rotation
        (None/0 = none).  Returns the effective values."""
        self._max_workers = self.pool.set_limits(
            self.project.id, max_workers=max_workers)["max_workers"] \
            if max_workers is not None else self._max_workers
        self._reserve_workers = self.pool.set_limits(
            self.project.id,
            reserve_workers=reserve_workers)["reserve_workers"] \
            if reserve_workers is not None else self._reserve_workers
        self._log("worker pool: "
                  + (f"max {self._max_workers} jobs" if self._max_workers
                     else "no job cap")
                  + (f", {self._reserve_workers} reserved"
                     if self._reserve_workers else ", shared"))
        return {"max_workers": self._max_workers,
                "reserve_workers": self._reserve_workers}

    def set_fuzzy(self, top_n: int) -> int:
        """Opt-in fuzzy prompt basis (KAI FUZZY): 0 = champion always
        (default); N > 0 = each generation's prompt is seeded with a RANDOM
        one of the top N scored iterations.  Also enables the bounded
        recent-outcomes section in the prompt.  Runtime only — resets on
        engine restart."""
        top_n = max(0, int(top_n))
        self._fuzzy_top_n = top_n
        mode = "ON" if top_n else "OFF (champion only)"
        self._log(f"fuzzy prompt basis: {mode}" + (f", top {top_n}" if top_n else ""))
        return top_n

    def stop(self) -> None:
        """Hard stop: cancel in-flight LLM streams, kill worker evals, stay
        stopped until start()."""
        if self.engine_state == STATE_STOPPED:
            return
        self._set_state(STATE_STOPPING)
        self._stop.set()
        self.sessions.cancel_all()
        # The worker pool is SHARED: stopping one engine must NOT kill
        # other projects' workers.  Unregister this project's handlers —
        # its queued jobs may still run, but their results are dropped.
        self.pool.unregister(self.project.id)
        # The engine's pipelines are gone: release their endpoint
        # reservations so the slots go back to the pool.
        try:
            self.orchestrator.release_pipeline_slots(self.project.id)
        except Exception:
            pass
        with self._lock:
            # Every queued/in-flight evaluation is a real generation —
            # record its cancellation instead of dropping the row.
            in_flight_gens = list(self._in_flight.keys())
            for g in in_flight_gens:
                self.state.append_history({"generation": g, "outcome": "cancelled", "detail": "engine stopped with evaluation in flight"})
            self._in_flight.clear()
        # Explicit stop cancels; don't resurrect these jobs after a later
        # restart.  Crash/server-close paths never reach this method and
        # keep pending_jobs.json for automatic recovery.
        self._journal_remove_generations(in_flight_gens)
        self.state.save()
        self._running = False
        self.state.data["active"] = False
        self.state.save()
        self.orchestrator.unregister_engine(self.project.id)
        self._set_state(STATE_STOPPED)
        self._log("engine stopped")


    # -- user controls (request semantics) --------------------------------
    def request_pause(self) -> bool:
        """Graceful pause: finish the active generation(s), then pause."""
        if self.engine_state in (STATE_RUNNING, STATE_JOINING):
            self._set_state(STATE_PAUSING)
            self.orchestrator.unregister_engine(self.project.id)
            self._log("pause requested — draining active generation")
            # A paused engine produces no generations: its endpoint
            # reservations go back to the pool so ACTIVE engines can use
            # the slots.  On resume the pipelines re-reserve on their next
            # call (the assignment is rebuilt, priority-first).
            try:
                self.orchestrator.release_pipeline_slots(self.project.id)
            except Exception:
                pass
        return True

    def request_resume(self) -> bool:
        """Cancel a pause (or restart after stop) and keep generating."""
        st = self.engine_state
        if st in (STATE_PAUSING, STATE_PAUSED):
            self._set_state(STATE_RUNNING)
            self.orchestrator.register_engine(self.project.id, auto=self._auto_gens)
            self._start_pending_restore_async()
            self._ensure_producers(self._parallel_gens)
        elif st in (STATE_STOPPED, STATE_STOPPING):
            self.start(parallel_gens=0 if self._auto_gens else self._parallel_gens)
        return True

    def request_stop(self) -> bool:
        self.stop()
        return True

    # ======================================================================
    # baseline bootstrap
    # ======================================================================

    def _next_generation(self) -> int:
        """Next generation number. Projects sharing a hashtag + code
        identity draw from the shared group counter so the SAME candidate
        has the SAME generation number in every project; standalone projects
        keep their local counter."""
        pool = getattr(self, "shared_pool", None)
        identity = self.project.code_identity
        if pool is not None and self.project.hashtags and identity:
            floor = int(self.state.data.get("generation", 0) or 0)
            gen = pool.allocate_generation(identity, floor=floor)
            self.state.data["generation"] = gen
            return gen
        return self.state.next_generation()

    def _generation_used(self, gen: int) -> bool:
        try:
            g = int(gen)
        except (TypeError, ValueError):
            return True
        if g <= 0:
            return True
        if (self.project.runs_dir / f"gen_{g:06d}").exists():
            return True
        if any(int(e.get("generation") or 0) == g for e in self.state.history):
            return True
        return False

    def _align_generation_with_pool(self, gen: int, gen_dir: Path,
                                    code: str) -> tuple:
        """If this semantic code already has a shared generation number,
        adopt that number (rename the fresh gen dir) instead of counting a
        second generation for the same code. Returns (gen, gen_dir, entry)
        where entry is the existing pool entry (or None)."""
        pool = getattr(self, "shared_pool", None)
        identity = self.project.code_identity
        if pool is None or not self.project.hashtags or not identity:
            return gen, gen_dir, None
        sha = skills_mod.semantic_hash(code, self._code_lang)
        existing = pool.lookup(identity, sha)
        target = int((existing or {}).get("source_generation") or 0)
        if target <= 0 or target == int(gen) or self._generation_used(target):
            return gen, gen_dir, existing
        new_dir = self.project.runs_dir / f"gen_{target:06d}"
        try:
            gen_dir.rename(new_dir)
        except OSError:
            return gen, gen_dir, existing
        # Keep the local monotonic counter ahead of the old allocated gen;
        # history/results for this candidate use the shared generation.
        return target, new_dir, existing

    def _inherit_shared_failure(self, entry: Dict[str, Any], gen: int) -> None:
        """Record a shared build/verify/score failure without re-running it."""
        # Reserve its hash immediately too: inherited failures have no
        # candidate directory, so only seen_hashes.json keeps restart
        # backfill from re-joining and re-recording the same failure.
        hashes = set()
        sha = str(entry.get("sha") or "")
        if sha:
            hashes.add(sha)
        code = entry.get("code")
        if isinstance(code, str) and code.strip():
            hashes.add(skills_mod.semantic_hash(code, self._code_lang))
        if hashes:
            with self._shared_lock:
                seen_file = self.project.path / "seen_hashes.json"
                seen = set(load_json(seen_file, []) or [])
                if not hashes <= seen:
                    seen |= hashes
                    save_json(seen_file, sorted(seen))
        provenance = {
            "project": entry.get("source_project", ""),
            "generation": entry.get("source_generation"),
            "sha": entry.get("sha", ""),
            "hashtags": entry.get("hashtags", []),
        }
        outcome = str(entry.get("source_outcome") or "shared_fail")
        if gen > int(self.state.data.get("generation", 0) or 0):
            self.state.data["generation"] = gen
        self.state.append_history({
            "generation": gen,
            "outcome": outcome,
            "shared_from": provenance,
            "detail": (f"SHARED[{provenance['project']}/gen"
                       f"{provenance['generation']}] inherited failure "
                       "(not re-run; same code identity/build harness)"),
        })
        self.state.save()
        self.results.append({"generation": gen, "outcome": outcome})
        self._emit_state()
        self._log(f"gen {gen}: shared {outcome} inherited from "
                  f"{provenance['project']} gen {provenance['generation']}")

    def _bootstrap_baseline(self) -> None:
        if self.state.best.get("fitness") is not None:
            return
        with self._pending_lock:
            if any(bool(j.get("baseline")) for j in self._pending_jobs.values()):
                self._log("baseline evaluation already pending — resuming it")
                return
        baseline = (self.project.spec.get("data") or {}).get("baseline_source")
        if not baseline:
            self._log("no baseline source configured — first evaluation establishes baseline")
            return
        src = self.project.path / baseline
        if not src.exists():
            self._log(f"baseline source missing: {src}")
            return
        gen = self._next_generation()
        gen_dir = self._make_gen_dir(gen)
        candidate = gen_dir / f"candidate{self._code_ext}"
        shutil.copy2(src, candidate)
        self._log(f"baseline evaluation (gen {gen}): {src.name}")
        self._submit(gen, str(candidate), gen_dir, baseline=True)

    # ======================================================================
    # producer loop
    # ======================================================================

    def _producer_loop(self, pipeline_id: int, stop_event: Optional[threading.Event] = None) -> None:
        while not self._stop.is_set() and not (stop_event is not None and stop_event.is_set()):

            try:
                if self.engine_state in (STATE_PAUSING, STATE_PAUSED, STATE_STOPPING, STATE_STOPPED, STATE_JOINING):
                    time.sleep(1.0)
                    continue
                self._refresh_spec()
                self._check_baseline_source()
                # Hashtag sharing: if another project with the same hashtag
                # and code identity published a valid candidate we have not
                # evaluated yet, score it here under THIS project's metrics,
                # constraints and goal instead of spending an LLM call.
                shared = self._take_shared_candidate()
                if shared is not None:
                    src_gen = int(shared.get("source_generation") or 0)
                    if src_gen > 0 and not self._generation_used(src_gen):
                        gen = src_gen
                        if gen > int(self.state.data.get("generation", 0) or 0):
                            self.state.data["generation"] = gen
                    else:
                        gen = self._next_generation()
                    gen_dir = self._make_gen_dir(gen)
                    candidate = gen_dir / f"candidate{self._code_ext}"
                    candidate.write_text(shared["code"], encoding="utf-8")
                    provenance = {
                        "project": shared.get("source_project", ""),
                        "generation": shared.get("source_generation"),
                        "sha": shared.get("sha", ""),
                        "hashtags": shared.get("hashtags", []),
                    }
                    (gen_dir / "source.txt").write_text(
                        f"shared_from {provenance['project']} gen "
                        f"{provenance['generation']} sha={provenance['sha']} "
                        f"hashtags={','.join(provenance['hashtags'])}\n",
                        encoding="utf-8")
                    self._submit(gen, str(candidate), gen_dir,
                                 gen_time=None, shared_from=provenance)
                    continue
                # NO GENERATION QUEUE.  A producer waits for an LLM slot as a
                # lightweight slot waiter; only after the slot is actually
                # granted does it allocate a generation number, read the
                # CURRENT champion, build the prompt/session and send the
                # request immediately.  If a worker finds a new best while
                # this producer was waiting, the request starts from that new
                # best instead of a stale queued prompt.
                gen: Optional[int] = None
                gen_dir: Optional[Path] = None
                prompt = ""
                session = None
                full_text: List[str] = []
                raw = ""
                llm_t0 = time.time()
                prepared = False
                # Waiting for a slot is cancellable by pipeline retirement;
                # an already-running generation is NOT (only engine stop or
                # explicit session cancellation may interrupt it).
                wait_cancel = _CancelFlag(self._stop, stop_event)
                active_cancel = _CancelFlag(self._stop)

                def _prepare():
                    nonlocal gen, gen_dir, prompt, session, llm_t0, prepared
                    gen = self._next_generation()
                    gen_dir = self._make_gen_dir(gen)
                    champion_path = self._champion_path()
                    code = self._champion_code()
                    code, champion_path = self._prompt_basis(champion_path, code)
                    if self.prompt_override_active and self.prompt_override:
                        prompt = self.prompt_override
                    else:
                        prompt = self._build_prompt(gen, code, champion_path)
                    (gen_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
                    session = self.sessions.begin(kind="code", gen=gen, prompt=prompt)
                    session.cancel = active_cancel
                    with self._lock:
                        self._active_generations += 1
                    prepared = True
                    llm_t0 = time.time()
                    return prompt, session

                def _push_full(token, count=1, reasoning=False):
                    if session is not None:
                        session.push(token, count, reasoning)
                    full_text.append(token)

                try:
                    try:
                        # Accumulate the FULL stream separately (uncapped) so
                        # llm_raw.txt keeps EVERY token, reasoning included.
                        raw, sid = self.orchestrator.request_stream(
                            "",
                            pipeline_id=pipeline_id,
                            on_token=_push_full,
                            cancel_event=wait_cancel,
                            session=None,
                            skill="generation",
                            engine_key=self.project.id,
                            reserve=self._reserve,
                            max_parallel=self._max_parallel,
                            prepare=_prepare,
                        )
                        self._gen_server[gen] = sid
                        session.finish(server_id=sid)
                        llm_time = round(time.time() - llm_t0, 1)
                    except GenerationCancelled:
                        why = (session.cancel_reason if session is not None else "") or "stop"
                        if session is not None:
                            session.finish(error=f"cancelled: {why}")
                        if gen is not None:
                            self.state.append_history({"generation": gen, "outcome": "cancelled",
                                                       "gen_time": round(time.time() - llm_t0, 1),
                                                       "detail": f"generation killed ({why})"})
                            self.state.save()
                            self._emit_state()
                            self._log(f"gen {gen}: cancelled ({why})")
                        continue
                    except ServerError as e:
                        if session is not None:
                            session.finish(error=str(e))
                            # NEVER lose a stream: write the full un-stripped token
                            # stream before recording the failure.
                            self._save_raw(gen_dir, full_text, raw)
                        if gen is not None:
                            self.state.append_history({"generation": gen, "outcome": "request_failed", "gen_time": round(time.time() - llm_t0, 1), "detail": str(e)[:300]})
                            self.state.save()
                            self._emit_state()
                            self._log(f"LLM request failed (gen {gen}): {e}")
                        else:
                            self._log(f"LLM request failed: {e}")
                        time.sleep(3.0)
                        continue
                    # Persist the FULL un-stripped stream (every token the
                    # model emitted, reasoning included) — NOT the stripped
                    # `raw`.  A thinking model that never closes its reasoning
                    # block yields raw="" but a full trace; losing it is losing
                    # the generation's entire reasoning.
                    self._save_raw(gen_dir, full_text, raw)
                    candidates = skills_mod.extract_code_candidates(
                        raw, self._code_lang, limit=self._max_candidates)
                    if not candidates:
                        self.state.append_history({"generation": gen, "outcome": "no_code", "gen_time": llm_time, "detail": "no extractable code"})
                        self.state.save()
                        self._emit_state()
                        time.sleep(2.0)
                        continue
                    extracted = candidates[0]
                    extracted = skills_mod.ensure_headers(extracted, self._code_lang)
                    # Shared generation identity: semantic-equal code is ONE
                    # shared generation (same number in every hashtag sibling).
                    old_gen = gen
                    gen, gen_dir, pool_entry = self._align_generation_with_pool(
                        gen, gen_dir, extracted)
                    if gen != old_gen:
                        self._gen_server[gen] = self._gen_server.pop(old_gen, None)
                    if pool_entry and str(pool_entry.get("source_outcome") or "") in _SHARED_FAIL_OUTCOMES:
                        self._inherit_shared_failure(pool_entry, gen)
                        continue
                    # Queue the remaining candidate blocks (best-first: the
                    # first is the latest block currently submitted).  If the
                    # build fails after the deterministic autofix is
                    # exhausted, the result handler pops the next and retries.
                    with self._lock:
                        self._candidate_queue[gen] = candidates[1:]
                    bad = skills_mod.find_dangerous(extracted, self._code_lang, allow=self._danger_allowlist())
                    if bad:
                        self.state.append_history({"generation": gen, "outcome": "rejected_dangerous", "gen_time": llm_time, "detail": bad})
                        self.state.save()
                        self._emit_state()
                        continue
                    violation = self._scope_check(extracted)
                    if violation:
                        self.state.append_history({"generation": gen, "outcome": "scope_violation", "gen_time": llm_time, "detail": violation})
                        self.state.save()
                        self._emit_state()
                        self._log(f"gen {gen}: {violation}")
                        continue
                    violation = self._diff_check(extracted)
                    if violation:
                        self.state.append_history({"generation": gen, "outcome": "diff_violation", "gen_time": llm_time, "detail": violation})
                        self.state.save()
                        self._emit_state()
                        self._log(f"gen {gen}: {violation}")
                        continue
                    candidate = gen_dir / f"candidate{self._code_ext}"
                    candidate.write_text(extracted, encoding="utf-8")
                    if self._dedup_check(extracted, gen, gen_dir, llm_time):
                        continue
                    self._submit(gen, str(candidate), gen_dir, gen_time=llm_time)
                finally:
                    # A session must NEVER stay "generating" after its
                    # producer iteration ends.
                    if session is not None and session.status == "generating":
                        session.finish(error="producer died mid-generation")
                    if prepared:
                        with self._lock:
                            self._active_generations = max(0, self._active_generations - 1)
            except Exception as e:
                self._log(f"producer error: {e}")
                time.sleep(2.0)

    def backfill_shared_candidates(self, remove_existing: bool = False) -> int:
        """JOINING phase: publish historical candidates, semantic-dedupe
        them into the hashtag pool and reserve every own run hash as
        already tested.

        The pool + completed backfill marks are persisted. For an unchanged
        (project, hashtags, code identity) this is a no-op on subsequent
        starts - no JOINING state, no rescan, and no republishing/rejoining
        of generations already in the group. Hashtag/identity changes force
        a fresh backfill (remove_existing=True)."""
        pool = getattr(self, "shared_pool", None)
        if pool is None:
            return 0
        tags = getattr(self.project, "hashtags", None) or []
        identity = getattr(self.project, "code_identity", None)
        if remove_existing and (not tags or not identity):
            # Hashtags were removed on the fly: drop this project's published
            # entries and its backfill mark instead of leaving stale pool
            # code visible to siblings.
            pool.remove_project(self.project.id)
            return 0
        if not tags or not identity:
            return 0
        if not remove_existing and pool.backfill_matches(self.project):
            return 0
        # One dedupe pass at a time per engine. A second trigger while the
        # first is still running is a no-op (JOINING is a transient phase,
        # not a state the project should repeatedly bounce through).
        if not self._backfill_lock.acquire(blocking=False):
            return 0
        try:
            prev = self._state
            joining = prev == STATE_RUNNING
            if joining:
                self._set_state(STATE_JOINING)
            try:
                count = self._backfill_shared_candidates_impl(remove_existing)
                pool.mark_backfilled(self.project)
                return count
            finally:
                if joining and self._state == STATE_JOINING:
                    self._set_state(STATE_RUNNING)
        finally:
            self._backfill_lock.release()

    def _backfill_shared_candidates_impl(self, remove_existing: bool = False) -> int:
        pool = getattr(self, "shared_pool", None)
        if pool is None or not self.project.hashtags or not self.project.code_identity:
            return 0
        if remove_existing:
            pool.remove_project(self.project.id)
        seen_file = self.project.path / "seen_hashes.json"
        # Hashes to reserve: every candidate dir (valid or not) plus every
        # shared-copy provenance in history (including inherited failures,
        # which have no run directory). Merge with the live seen file under
        # the shared lock at the end so concurrent producers cannot lose
        # updates.
        seen_add = set()
        # Outcome/metrics map: results.csv has all generations even when the
        # history ring has rolled; state.history carries richer details.
        hist_by_gen: Dict[int, Dict[str, Any]] = {}
        for entry in self.state.history:
            shared_from = entry.get("shared_from")
            if isinstance(shared_from, dict):
                sha = str(shared_from.get("sha") or "")
                if sha:
                    seen_add.add(sha)
            try:
                hist_by_gen[int(entry.get("generation") or 0)] = entry
            except (TypeError, ValueError):
                pass
        results_by_gen: Dict[int, Dict[str, Any]] = {}
        for row in self.results.read():
            try:
                results_by_gen[int(row.get("generation") or 0)] = row
            except (TypeError, ValueError):
                pass
        valid_outcomes = set(_SHARED_PUBLISH_OUTCOMES)
        published = 0
        published_hashes = set()
        runs_dir = self.project.runs_dir
        if runs_dir.exists():
            for gen_dir in sorted(runs_dir.glob("gen_*")):
                try:
                    gen = int(gen_dir.name[4:])
                except ValueError:
                    continue
                cand = gen_dir / f"candidate{self._code_ext}"
                if not cand.is_file():
                    continue
                try:
                    code = cand.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    # A corrupt/binary historical candidate must not abort
                    # the whole backfill (which would leave the project
                    # unmarked and make every later start re-enter JOINING).
                    continue
                if not code.strip():
                    continue
                h = skills_mod.semantic_hash(code, self._code_lang)
                seen_add.add(h)
                hist = hist_by_gen.get(gen) or {}
                row = results_by_gen.get(gen) or {}
                outcome = str(hist.get("outcome") or row.get("outcome") or "")
                if outcome not in valid_outcomes:
                    continue
                if hist.get("shared_from"):
                    # Already a shared copy handled by its source project.
                    continue
                if h in published_hashes:
                    continue
                published_hashes.add(h)
                metrics = hist.get("metrics") or {}
                if not metrics:
                    schema = (self.project.spec.get("metrics") or {})
                    metrics = {k: row[k] for k in schema if k in row and row[k] != ""}
                # Batch persistence: mark_backfilled() saves the pool once.
                pool.publish(self.project, gen, code,
                             metrics=metrics, outcome=outcome, sha=h,
                             persist=False)
                published += 1
        with self._shared_lock:
            seen = set(load_json(seen_file, []) or [])
            seen |= seen_add
            save_json(seen_file, sorted(seen))
        if published:
            self._log(f"shared backfill: published {published} historical candidate(s)")
        return published

    def _take_shared_candidate(self) -> Optional[Dict[str, Any]]:
        """Consume one unseen compatible candidate from the hashtag pool.

        The hash is reserved in this project's seen_hashes.json immediately
        (under a lock) so parallel producers never score the same shared
        candidate twice.  The candidate still goes through THIS project's
        guardrails and own pipeline; only the code is shared, not the score.
        """
        pool = getattr(self, "shared_pool", None)
        if pool is None or not self.project.hashtags or not self.project.code_identity:
            return None
        with self._shared_lock:
            seen_file = self.project.path / "seen_hashes.json"
            seen = set(load_json(seen_file, []) or [])
            while True:
                entry = pool.take(self.project, seen)
                if entry is None:
                    return None
                code = str(entry.get("code") or "")
                if not code.strip():
                    continue
                h = skills_mod.semantic_hash(code, self._code_lang)
                if h in seen:
                    continue
                seen.add(h)
                # A pool entry written by a non-engine publisher may carry a
                # raw sha; reserve it too so take() can never return it again.
                if entry.get("sha"):
                    seen.add(str(entry["sha"]))
                save_json(seen_file, sorted(seen))
                if str(entry.get("source_outcome") or "") in _SHARED_FAIL_OUTCOMES:
                    src_gen = int(entry.get("source_generation") or 0)
                    self._inherit_shared_failure(
                        entry, src_gen if src_gen > 0 else self._next_generation())
                    continue
                if code.strip() == self._champion_code().strip():
                    continue
                bad = skills_mod.find_dangerous(code, self._code_lang,
                                                allow=self._danger_allowlist())
                if bad:
                    self._log(f"shared candidate rejected by guardrails: {bad}")
                    continue
                violation = self._scope_check(code) or self._diff_check(code)
                if violation:
                    self._log(f"shared candidate {violation}")
                    continue
                return {**entry, "code": code, "hash": h}

    def _publish_shared(self, gen: int, job: Optional[Dict[str, Any]],
                        result: Dict[str, Any]) -> None:
        """Publish a candidate (valid or shareable failure) to this
        project's hashtag groups."""
        pool = getattr(self, "shared_pool", None)
        if pool is None or not job or job.get("baseline") or job.get("shared_from"):
            return
        if str(result.get("outcome") or "") not in _SHARED_PUBLISH_OUTCOMES:
            return
        if not self.project.hashtags or not self.project.code_identity:
            return
        candidate = job.get("candidate")
        if not candidate:
            gen_dir = job.get("gen_dir")
            if gen_dir:
                candidate = str(Path(gen_dir) / f"candidate{self._code_ext}")
        if not candidate:
            return
        try:
            code = Path(candidate).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        pool.publish(self.project, gen, code,
                     metrics=result.get("metrics") or {},
                     outcome=result.get("outcome"),
                     sha=skills_mod.semantic_hash(code, self._code_lang))

    def _load_pending_jobs(self) -> None:
        """Load the durable pending-job journal from disk."""
        data = load_json(self._pending_file, {})
        jobs: Dict[str, Dict[str, Any]] = {}
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict):
                    jobs[str(k)] = dict(v)
        elif isinstance(data, list):
            for v in data:
                if isinstance(v, dict) and v.get("job_id"):
                    jobs[str(v["job_id"])] = dict(v)
        with self._pending_lock:
            self._pending_jobs = jobs

    def _persist_pending_locked(self) -> None:
        try:
            save_json(self._pending_file, self._pending_jobs)
        except Exception as e:
            self._log(f"pending journal save failed: {e}")

    def _journal_job(self, job: Dict[str, Any]) -> None:
        jid = str(job.get("job_id") or "")
        if not jid:
            return
        try:
            record = json.loads(json.dumps(job, default=str))
        except Exception:
            record = dict(job)
        with self._pending_lock:
            self._pending_jobs[jid] = record
            self._persist_pending_locked()

    def _journal_remove(self, job_id: Optional[str]) -> None:
        if not job_id:
            return
        with self._pending_lock:
            if self._pending_jobs.pop(str(job_id), None) is not None:
                self._persist_pending_locked()

    def _journal_remove_generations(self, gens: List[int]) -> None:
        gset = set()
        for g in gens:
            try:
                gset.add(int(g))
            except (TypeError, ValueError):
                pass
        if not gset:
            return
        with self._pending_lock:
            changed = False
            for jid in list(self._pending_jobs):
                try:
                    gen = int(self._pending_jobs[jid].get("generation"))
                except (TypeError, ValueError):
                    continue
                if gen in gset:
                    self._pending_jobs.pop(jid, None)
                    changed = True
            if changed:
                self._persist_pending_locked()

    def _completed_generation_ids(self) -> set:
        """Generations already tested (results.csv) or terminally recorded
        in history (including guardrail rejections that never reach a worker)."""
        done = set()
        for row in self.results.read():
            try:
                done.add(int(row.get("generation")))
            except (TypeError, ValueError):
                pass
        for entry in self.state.history:
            try:
                gen = int(entry.get("generation"))
            except (TypeError, ValueError):
                continue
            outcome = str(entry.get("outcome") or "")
            if outcome and outcome not in ("llm_repair", "baseline_source_changed"):
                done.add(gen)
        return done

    def _prune_pending_jobs(self) -> None:
        """Drop journal entries that are already tested or whose candidate
        disappeared; keep exactly one (latest) job per untested generation."""
        done = self._completed_generation_ids()
        with self._pending_lock:
            changed = False
            seen_gen: Dict[int, str] = {}
            # Newest journal entries win for a duplicate generation (e.g. a
            # candidate-fallback re-submit before the old job's result).
            for jid in reversed(list(self._pending_jobs)):
                job = self._pending_jobs[jid]
                try:
                    gen = int(job.get("generation"))
                except (TypeError, ValueError):
                    self._pending_jobs.pop(jid, None)
                    changed = True
                    continue
                cand = str(job.get("candidate") or "")
                if gen in done or not cand or not Path(cand).is_file():
                    self._pending_jobs.pop(jid, None)
                    changed = True
                    continue
                if gen in seen_gen:
                    self._pending_jobs.pop(jid, None)
                    changed = True
                    continue
                seen_gen[gen] = jid
            if changed:
                self._persist_pending_locked()

    @staticmethod
    def _inflight_entry(job: Dict[str, Any]) -> Dict[str, Any]:
        gen = int(job.get("generation") or 0)
        entry = {k: v for k, v in job.items()
                 if k not in ("candidate", "workdir", "context", "project_id",
                              "registry_root", "generation", "baseline",
                              "job_id", "gen_time")}
        entry.update({
            "generation": gen,
            "baseline": bool(job.get("baseline")),
            "gen_dir": str(job.get("workdir") or job.get("gen_dir") or ""),
            "job_id": job.get("job_id"),
            "gen_time": job.get("gen_time"),
        })
        return entry

    def _collect_pending_jobs(self) -> List[Dict[str, Any]]:
        """Collect durable pending jobs + recover untested run directories.
        Does not block on the worker queue; the caller submits them (sync for
        tests or on a background thread during startup)."""
        self._load_pending_jobs()
        self._prune_pending_jobs()
        done = self._completed_generation_ids()
        with self._pending_lock:
            jobs_by_gen: Dict[int, Dict[str, Any]] = {}
            for jid, job in self._pending_jobs.items():
                try:
                    gen = int(job.get("generation"))
                except (TypeError, ValueError):
                    continue
                jobs_by_gen[gen] = dict(job)
        runs_dir = self.project.runs_dir
        if runs_dir.exists():
            baseline_src = (self.project.spec.get("data") or {}).get("baseline_source")
            baseline_sha = None
            if baseline_src:
                bsrc = self.project.path / baseline_src
                if bsrc.is_file():
                    try:
                        baseline_sha = file_sha256(bsrc)
                    except OSError:
                        baseline_sha = None
            with self._lock:
                inflight_gens = set(self._in_flight)
                has_baseline_inflight = any(
                    bool(j.get("baseline")) for j in self._in_flight.values())
            for gen_dir in sorted(runs_dir.glob("gen_*")):
                try:
                    gen = int(gen_dir.name[4:])
                except ValueError:
                    continue
                cand = gen_dir / f"candidate{self._code_ext}"
                if not cand.is_file():
                    continue
                if gen in done or gen in inflight_gens or gen in jobs_by_gen:
                    continue
                baseline = False
                if baseline_sha:
                    try:
                        baseline = file_sha256(cand) == baseline_sha
                    except OSError:
                        baseline = False
                if baseline and (self.state.best.get("fitness") is not None
                                 or has_baseline_inflight):
                    continue
                job = self._build_job(gen, str(cand), gen_dir, baseline=baseline)
                try:
                    self._pending_lock.acquire()
                    self._pending_jobs[str(job["job_id"])] = job
                    self._persist_pending_locked()
                    self._pending_lock.release()
                except Exception:
                    try:
                        self._pending_lock.release()
                    except Exception:
                        pass
                jobs_by_gen[gen] = job
                self._log(f"recovered untested candidate gen {gen}")
        return [jobs_by_gen[g] for g in sorted(jobs_by_gen)]

    def _submit_pending_job(self, job: Dict[str, Any]) -> bool:
        try:
            gen = int(job.get("generation"))
        except (TypeError, ValueError):
            return False
        with self._lock:
            if gen in self._in_flight:
                return False
            self._in_flight[gen] = self._inflight_entry(job)
        try:
            self.pool.submit(job)
            self._log(f"restored pending job gen {gen} "
                      f"({Path(str(job.get('candidate') or '')).name})")
            return True
        except Exception as e:
            with self._lock:
                self._in_flight.pop(gen, None)
            self._log(f"pending job restore failed gen {gen}: {e}")
            return False

    def _restore_pending_jobs(self) -> int:
        """Re-submit untested candidates left by a previous server process.
        Safe/idempotent: a generation already in results.csv or in this
        engine's ``_in_flight`` map is skipped, so restarting cannot run a
        scored candidate twice or duplicate a live job."""
        jobs = self._collect_pending_jobs()
        return sum(1 for job in jobs if self._submit_pending_job(job))

    def _start_pending_restore_async(self) -> None:
        """Collect synchronously (so no producer race) and submit on a
        background thread: a deep backlog must not block server startup or
        the public HTTP listener."""
        jobs = self._collect_pending_jobs()
        if not jobs:
            return
        if self._restore_thread is not None and self._restore_thread.is_alive():
            return
        def run():
            for job in jobs:
                self._submit_pending_job(job)
        t = threading.Thread(target=run, daemon=True,
                             name=f"pending-restore-{self.project.id}")
        self._restore_thread = t
        t.start()

    def _build_job(self, gen: int, candidate: str, gen_dir: Path,
                   baseline: bool = False, gen_time: Optional[float] = None,
                   **extra: Any) -> Dict[str, Any]:
        job_id = f"{int(time.time() * 1000)}-{gen}-{random.randint(0, 9999)}"
        context = {} if baseline else self._abort_context()
        # Compile-loop caps (KAI AUTOFIX > spec engine.autofix > config
        # autofix) reach the pipeline worker through the job context.
        if not baseline:
            context["autofix_max_tries"] = self._autofix_effective()["max_tries"]
        job = {
            "job_id": job_id,
            "generation": gen,
            "candidate": candidate,
            "workdir": str(gen_dir),
            "baseline": baseline,
            "gen_time": gen_time,
            # The shared pool's workers resolve the project PER JOB — the
            # engine's own registry root so temp projects never leak into
            # the real projects/ tree.
            "project_id": self.project.id,
            "registry_root": str(self.registry.root),
            "context": context,
        }
        job.update(extra)
        return job

    def _submit(self, gen: int, candidate: str, gen_dir: Path, baseline: bool = False,
                gen_time: Optional[float] = None, **extra: Any) -> None:
        job = self._build_job(gen, candidate, gen_dir, baseline=baseline,
                              gen_time=gen_time, **extra)
        self._journal_job(job)
        with self._lock:
            self._in_flight[gen] = self._inflight_entry(job)
        self.pool.submit(job)

    def _try_next_candidate(self, gen: int, job: Optional[Dict[str, Any]]) -> bool:
        """Pop the next queued candidate block (best-first after the first)
        and re-submit it for a fresh pipeline run.  Returns False when there
        is no candidate left (caller records the failure) or the candidate
        fails a guardrail."""
        if not job:
            return False
        with self._lock:
            queue = self._candidate_queue.get(gen)
            if not queue:
                return False
            nxt = queue.pop(0)
        if not nxt.strip():
            return self._try_next_candidate(gen, job)
        nxt = skills_mod.ensure_headers(nxt, self._code_lang)
        bad = skills_mod.find_dangerous(nxt, self._code_lang, allow=self._danger_allowlist())
        if bad:
            self._log(f"gen {gen}: candidate fallback REJECTED by guardrails: {bad}")
            return self._try_next_candidate(gen, job)
        violation = self._scope_check(nxt)
        if violation:
            self._log(f"gen {gen}: candidate fallback {violation}")
            return self._try_next_candidate(gen, job)
        violation = self._diff_check(nxt)
        if violation:
            self._log(f"gen {gen}: candidate fallback {violation}")
            return self._try_next_candidate(gen, job)
        gen_dir = Path(job["gen_dir"])
        candidate = gen_dir / f"candidate{self._code_ext}"
        candidate.write_text(nxt, encoding="utf-8")
        self._log(f"gen {gen}: build failed after autofix — trying next candidate block")
        self._submit(gen, str(candidate), gen_dir, gen_time=job.get("gen_time"))
        return True

    def _abort_context(self) -> Dict[str, Any]:
        """Score early-abort rules: a candidate whose live metric already
        provably cannot beat the champion is killed mid-benchmark."""
        rules: Dict[str, Dict[str, Any]] = {}
        best = self.state.best or {}
        best_metrics = best.get("metrics") or {}
        if not best_metrics:
            return {"score_abort": {}}
        schema = (self.project.spec or {}).get("metrics", {})
        select = (self.project.spec or {}).get("select") or {}
        try:
            hyst = float(select.get("hysteresis", 1.0) or 1.0)
        except (TypeError, ValueError):
            hyst = 1.0
        hyst = max(1.0, hyst)
        for key, spec_m in schema.items():
            bv = best_metrics.get(key)
            if bv is None:
                continue
            try:
                bv = float(bv)
            except (TypeError, ValueError):
                continue
            direction = (spec_m or {}).get("direction", "lower")
            if bv <= 0:
                continue
            if direction == "lower":
                rules[key] = {"direction": "lower", "limit": bv * hyst}
            elif direction == "higher":
                rules[key] = {"direction": "higher", "limit": bv / hyst}
        return {"score_abort": rules}
    def submit_custom_code(self, code: str, source: str = "user", language: Optional[str] = None) -> Dict[str, Any]:
        lang = language or self._code_lang
        gen = self._next_generation()
        gen_dir = self._make_gen_dir(gen)
        code = skills_mod.ensure_headers(code, lang)
        gen, gen_dir, _pool_entry = self._align_generation_with_pool(
            gen, gen_dir, code)
        bad = skills_mod.find_dangerous(code, lang, allow=self._danger_allowlist())
        if bad:
            raise ValueError(f"rejected dangerous code: {bad}")
        candidate = gen_dir / f"candidate{ext_from_lang(lang)}"
        candidate.write_text(code, encoding="utf-8")
        (gen_dir / "source.txt").write_text(source, encoding="utf-8")
        self._submit(gen, str(candidate), gen_dir)
        return {"generation": gen, "queued": True}

    def _make_gen_dir(self, gen: int) -> Path:
        d = self.project.runs_dir / f"gen_{gen:06d}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _save_raw(gen_dir: Path, full_text: List[str], raw: str) -> None:
        """Persist the generation's raw LLM output to llm_raw.txt UNSTRIPPED.

        `full_text` is every streamed token (reasoning included, uncapped);
        `raw` is the strip_reasoning'd return.  Full stream wins — a thinking
        model that never closed its reasoning block yields raw="" but a full
        trace, and that trace is the whole point of the archive.  Never store
        the stripped version as the raw record."""
        body = "".join(full_text) if full_text else (raw or "")
        if not body.strip():
            return
        try:
            (gen_dir / "llm_raw.txt").write_text(body, encoding="utf-8")
        except OSError:
            pass

    # ======================================================================
    # champion helpers
    # ======================================================================

    def _champion_path(self) -> str:
        best = self.state.best
        if best.get("code_path") and Path(best["code_path"]).exists():
            return best["code_path"]
        default = self.project.best_dir / f"program{self._code_ext}"


        if default.exists():
            return str(default)
        return str(default)

    def _champion_code(self) -> str:
        try:
            return Path(self._champion_path()).read_text(encoding="utf-8")
        except Exception:
            return ""

    def _danger_allowlist(self) -> List[str]:
        """Project-approved dangerous patterns already present in the
        fixed production baseline (e.g. temp-file unlink/system calls)."""
        guard = (self.project.spec.get("guardrails") or {})
        allow = guard.get("allow_extra") or []
        return [str(x) for x in allow]

    def _scope_check(self, code: str) -> Optional[str]:
        """Edit-scope guard: when the spec declares data.edit_scope (a list
        of function names), a candidate that changes functions OUTSIDE that
        set is rejected before it ever reaches the pipeline.  Heuristic
        (regex function extraction), but it catches the common whole-file
        rewrite where the model touches unrelated code.  Returns a violation
        message, or None if the candidate is allowed."""
        scope = (self.project.spec.get("data") or {}).get("edit_scope")
        if not scope:
            return None
        allowed = {str(s) for s in scope} if isinstance(scope, list) else {str(scope)}
        if not allowed or "*" in allowed:
            return None
        champ = self._champion_code()
        if not champ or champ.startswith("// no champion"):
            return None
        champ_names = skills_mod.extract_function_names(champ, self._code_lang)
        cand_names = skills_mod.extract_function_names(code, self._code_lang)
        changed = (champ_names | cand_names) - (champ_names & cand_names)
        if not champ_names and not cand_names:
            return None  # nothing to compare — let the pipeline judge
        outside = changed - allowed
        if outside:
            return (f"edit scope violated: candidate changes function(s) "
                    f"{sorted(outside)} outside the allowed set {sorted(allowed)}")
        return None

    def _diff_check(self, code: str) -> Optional[str]:
        """One-change diff guard (P1.13): when the spec declares
        data.max_changed_lines (a non-negative int), a candidate that
        touches more than that many lines vs the champion is rejected
        before the pipeline.  The *value* of a "change ONE thing" mule is
        attribution; a whole-file rewrite defeats it.  Line-level
        (difflib), not literal-level — interpretable, and it forces the
        model to make a targeted edit.  A guardrail, not a prompt;
        absent (or 0) = off.  Returns a violation message, or None."""
        cap = (self.project.spec.get("data") or {}).get("max_changed_lines")
        if cap is None:
            return None
        try:
            cap = int(cap)
        except (TypeError, ValueError):
            return None
        if cap <= 0:
            return None
        champ = self._champion_code()
        if not champ or champ.startswith("// no champion"):
            return None
        changed = count_changed_lines(champ, code)
        if changed > cap:
            return (f"diff guard: candidate changes {changed} line(s), "
                    f"over the {cap}-line single-change limit — make a targeted "
                    f"edit, or raise data.max_changed_lines")
        return None

    def _dedup_check(self, code: str, gen: int, gen_dir: Path, gen_time: Optional[float] = None) -> bool:
        # The project language matters: semantic_hash defaults to the C
        # normalizer, which treats `//` as a comment — on python (and other
        # hash-comment languages) floor division would be stripped before
        # hashing, silently discarding distinct candidates as duplicates.
        h = skills_mod.semantic_hash(code, self._code_lang)
        seen_file = self.project.path / "seen_hashes.json"
        # Same lock as _take_shared_candidate/_backfill: parallel producers
        # and shared imports must never overwrite each other's seen hash.
        with self._shared_lock:
            seen = set(load_json(seen_file, []) or [])
            if h in seen:
                duplicate = True
            else:
                seen.add(h)
                save_json(seen_file, sorted(seen))
                duplicate = False
        if duplicate:
            self.state.append_history({"generation": gen, "outcome": "duplicate_skip", "gen_time": gen_time, "detail": h[:16]})
            self.state.save()
            self._emit_state()
            return True
        return False

    # ======================================================================
    # spec freshness / baseline drift / fuzzy basis / retention
    # ======================================================================

    def _preflight_toolchain(self) -> bool:
        """Refuse to start when a compiled language has no usable toolchain
        on this host — halting here beats burning generations of build_fail
        (e.g. gcc missing on a Windows box).  Interpreted languages always
        pass: the engine's own interpreter is the toolchain."""
        from .languages import find_toolchain, toolchain_candidates
        lang = self.project.spec.get("language") or ""
        cands = toolchain_candidates(lang)
        if cands and not find_toolchain(lang):
            msg = (f"no {lang} toolchain on PATH (tried: {', '.join(cands)}) — "
                   f"install a compiler for this project's language, then start again")
            self._startup_error = msg
            self.state.data["active"] = False
            self._log("preflight failed — " + msg)
            return False
        self._startup_error = ""
        return True

    def _refresh_spec(self) -> None:
        """Re-read project.json so spec changes (timeouts, metrics, engine
        knobs) apply at the NEXT generation instead of only after a restart.
        Cheap — one small JSON read per generation."""
        self.project.reload()
        self._code_ext = ext_from_lang(self.project.spec.get("language", "c"))
        self._code_lang = str(self.project.spec.get("language", "c"))
        self._code_fence = fence_from_lang(self._code_lang)

    def _check_baseline_source(self) -> None:
        """Detect when data.baseline_source changed since the engine (or the
        previous run) recorded it.  A changed baseline means the stored
        champion was measured against a different file — warn loudly AND
        re-evaluate the new baseline so selection compares against the
        right number instead of a stale champion."""
        baseline = (self.project.spec.get("data") or {}).get("baseline_source")
        if not baseline:
            return
        src = self.project.path / baseline
        h = file_sha256(src) if src.exists() else None
        stored = self.state.data.get("baseline_source_hash")
        if stored is None:
            self.state.data["baseline_source_hash"] = h
            self.state.save()
            return
        if h != stored:
            self.state.data["baseline_source_hash"] = h
            self.state.append_history({
                "generation": self.state.generation,
                "outcome": "baseline_source_changed",
                "detail": (f"baseline '{baseline}' changed since last run — "
                           "champion comparison point is stale"),
            })
            self.state.save()
            self._emit_state()
            self._log(f"WARNING: baseline source '{baseline}' changed — comparison point is stale")
            # Queue ONE re-evaluation of the new baseline (never while one is
            # already in flight); its result becomes the new champion.
            if not self._baseline_reeval_pending:
                self._baseline_reeval_pending = True
                self._queue_baseline_reeval()

    def _queue_baseline_reeval(self) -> None:
        """Evaluate the (changed) baseline_source through the real pipeline.
        The result is forced to become the champion in _apply_result — the
        stored champion was measured against the OLD baseline and is stale."""
        baseline = (self.project.spec.get("data") or {}).get("baseline_source")
        if not baseline:
            return
        src = self.project.path / baseline
        if not src.exists():
            self._baseline_reeval_pending = False
            self._log(f"baseline re-evaluation skipped: baseline source missing: {src}")
            return
        gen = self._next_generation()
        gen_dir = self._make_gen_dir(gen)
        candidate = gen_dir / f"candidate{self._code_ext}"
        shutil.copy2(src, candidate)
        self._log(f"baseline re-evaluation (gen {gen}): {src.name}")
        self._submit(gen, str(candidate), gen_dir, baseline=True, baseline_reeval=True)

    def _prompt_basis(self, champion_path: str, code: str) -> tuple:
        """(code, path) to seed this generation's prompt.  Default: the
        champion.  Fuzzy mode (FUZZY <n>): a random one of the top N scored
        iterations, so different pipelines explore around different local
        optima instead of all hammering the same file."""
        if self._fuzzy_top_n <= 0:
            return code, champion_path
        rows = [r for r in self.results.read()
                if str(r.get("fitness", "")).replace(".", "", 1).isdigit()]
        if len(rows) <= 1:
            return code, champion_path
        score_key, score_type = self._active_score_type()
        direction = score_type.get("direction", "higher")
        scored = []
        for r in rows:
            try:
                f = float(r["fitness"])
            except (TypeError, ValueError):
                continue
            g = int(r.get("generation", 0))
            cand = self.project.runs_dir / f"gen_{g:06d}" / f"candidate{self._code_ext}"
            if cand.exists():
                scored.append((f, g, cand))
        if not scored:
            return code, champion_path
        scored.sort(key=lambda t: t[0], reverse=(direction == "higher"))
        top = scored[:max(1, self._fuzzy_top_n)]
        _f, g, cand = random.choice(top)
        try:
            return cand.read_text(encoding="utf-8"), str(cand)
        except Exception:
            return code, champion_path

    def _valid_rate(self, window: int = 20) -> Dict[str, Any]:
        """Rolling telemetry: fraction of recent generations that scored OK,
        plus per-outcome counts — a run gone toxic (90% build_fail/repair
        churn) is visible at a glance instead of buried in history."""
        hist = self.state.history[-window:]
        counts: Dict[str, int] = {}
        for h in hist:
            counts[h.get("outcome", "?")] = counts.get(h.get("outcome", "?"), 0) + 1
        good = counts.get("ok", 0) + counts.get("valid", 0)
        total = len(hist)
        return {"window": total, "valid_rate": round(good / total, 3) if total else None,
                "outcome_counts": counts}

    def _maybe_prune_runs(self) -> None:
        """Opt-in retention: spec engine.retention {keep_last, keep_best} —
        delete old per-generation dirs beyond the window, always keeping the
        champion's generation and anything still in flight."""
        retention = (self.project.spec.get("engine") or {}).get("retention") or {}
        if not retention.get("enabled"):
            return
        keep_last = max(1, int(retention.get("keep_last", 50) or 50))
        keep_best = bool(retention.get("keep_best", True))
        cutoff = self.state.generation - keep_last
        best_gen = int((self.state.best or {}).get("generation", -1) or -1)
        with self._lock:
            inflight = set(self._in_flight.keys())
        for d in self.project.runs_dir.iterdir():
            if not d.is_dir() or not d.name.startswith("gen_"):
                continue
            try:
                g = int(d.name[4:])
            except ValueError:
                continue
            if g >= cutoff or g in inflight:
                continue
            if keep_best and g == best_gen:
                continue
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass

    def _write_diff_summary(self, gen_dir: Path, candidate: str) -> None:
        """Machine-readable diff summary against the baseline, written next
        to each scored generation — harvesting/attribution without hand-diffing."""
        baseline = (self.project.spec.get("data") or {}).get("baseline_source")
        if not baseline:
            return
        src = self.project.path / baseline
        if not src.exists():
            return
        try:
            import difflib
            a = src.read_text(encoding="utf-8", errors="replace").splitlines()
            b = Path(candidate).read_text(encoding="utf-8", errors="replace").splitlines()
            sm = difflib.SequenceMatcher(None, a, b)
            added = removed = 0
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "insert":
                    added += i2 - i1 or j2 - j1
                elif tag == "delete":
                    removed += i2 - i1 or j2 - j1
                elif tag == "replace":
                    added += j2 - j1
                    removed += i2 - i1
            save_json(gen_dir / "diff.json", {
                "candidate": Path(candidate).name,
                "baseline": str(src.name),
                "baseline_lines": len(a),
                "candidate_lines": len(b),
                "added_lines": added,
                "removed_lines": removed,
                "changed_lines": added + removed,
            })
        except Exception:
            pass

    # ======================================================================
    # prompt assembly
    # ======================================================================

    def _build_prompt(self, gen: int, code: str, champion_path: str) -> str:
        spec = self.project.spec
        schema = spec.get("metrics", {})
        best = self.state.best
        best_metrics = best.get("metrics", {})
        metric_lines = []
        for key, ms in schema.items():
            val = best_metrics.get(key)
            val_s = f"{float(val):.4f}" if val is not None else "N/A"
            metric_lines.append(
                f"  {key}: {val_s} {ms.get('unit', '')} ({ms.get('direction', 'higher')}-better, weight {ms.get('weight', 1.0)})"
            )
        metric_table = "\n".join(metric_lines) if metric_lines else "  (no metrics yet — first evaluation establishes baseline)"

        memo = self._last_memo()
        memory_section = ""
        lesson = self.memory.load_lesson()
        if lesson:
            memory_section += f"=== LESSON FROM LAST ITERATION ===\n{lesson[:2000]}\n\n"

        if memo:
            memory_section += f"=== DEEPWORK MEMO ===\n{memo[:2000]}\n\n"
        kc = self.memory.keyword_counts(limit=10)
        if kc:
            memory_section += "=== KEYWORD FREQUENCIES (lessons/memos) ===\n" + ", ".join(f"{k}:{v}" for k, v in kc.items()) + "\n\n"
        memory_section += "=== RECENT HISTORY ===\n" + self.memory.build_history_blob()
        # Fuzzy mode doubles as the mule's own memory: bounded recent scored
        # outcomes (config -> size, delta vs champion) so the model can see
        # its own measured results instead of guessing.
        if self._fuzzy_top_n > 0:
            recent_rows = [r for r in self.results.read()[-10:]
                           if str(r.get("fitness", "")).replace(".", "", 1).isdigit()]
            if recent_rows:
                lines = ["=== RECENT SCORED OUTCOMES (last 10) ==="]
                for r in recent_rows:
                    try:
                        f = float(r["fitness"])
                    except (TypeError, ValueError):
                        continue
                    best_f = best.get("fitness")
                    delta = ""
                    if best_f:
                        try:
                            base = float(best_f)
                            if base:
                                pct = (f - base) / base * 100.0
                                delta = f" (delta {pct:+.1f}% vs champion)"
                        except (TypeError, ValueError):
                            pass
                    metrics_str = " ".join(f"{k}={v}" for k, v in r.items()
                                            if k not in ("generation", "outcome", "fitness") and v != "")
                    lines.append(f"  gen {r.get('generation')}: {r.get('outcome')} {metrics_str}{delta}".rstrip())
                memory_section += "\n".join(lines) + "\n\n"

        contract = str((spec.get("data") or {}).get("contract_text") or spec.get("description", ""))
        scope = (spec.get("data") or {}).get("edit_scope")
        try:
            code_char_limit = max(1000, int((spec.get("data") or {}).get("code_char_limit", 30000) or 30000))
        except (TypeError, ValueError):
            code_char_limit = 30000

        variables = {
            "goal": spec.get("prompts", {}).get("goal", spec.get("description", "Improve the program.")),
            "best_metrics": "Champion metrics: " + (", ".join(f"{k}={v}" for k, v in best_metrics.items()) or "N/A"),
            "metric_table": metric_table,
            "memory_section": memory_section,
            "champion_path": champion_path,
            "lang_fence": self._code_fence,
            "current_code": code[-code_char_limit:],
            "contract": contract,
            "scope_names": ", ".join(sorted(
                {str(s) for s in scope} if isinstance(scope, list) else [str(scope)]
            )) if scope else "",
            # Legacy aliases (ported prompts from the original harnesses)
            "TARGET_FILE": str((spec.get("data") or {}).get("score_target", "")),
            "ORIGINAL_SIZE": str(self._target_size(spec)),
            "BEST_SIZE": str(best_metrics.get("compressed_size", "N/A")) if best_metrics else "N/A",
            "BEST_RATIO": self._best_ratio(spec, best_metrics),
            "HISTORY_BLOB": self.memory.build_history_blob(),
            "CURRENT_CODE": code[-code_char_limit:],
            "STAGNATION": str(self.state.stagnation),
        }
        # Sloppy goals become measurable directives; tier-aware output
        # contract appended for the model size at hand.
        from .promptlib import detect_tier, expand_goal, generation_boost
        variables["goal"] = expand_goal(variables["goal"])
        spec_for_prompt = dict(spec)
        spec_for_prompt["prompts"] = {**(spec.get("prompts") or {}), "goal": variables["goal"]}
        # Merge framework default blocks with project blocks (project wins),
        # then assemble per the spec's block configuration.
        from .skills import load_blocks
        default_dir = Path(__file__).resolve().parent / "prompts_blocks"
        merged = load_blocks(default_dir)
        merged.update(load_blocks(self.project.prompts_dir / "blocks"))
        prompt = skills_mod.assemble_prompt(
            spec_for_prompt,
            variables,
            self.project.prompts_dir / "blocks",
            stage="generation",
            blocks=merged,
            default_structural=(["contract", "metrics", "memory", "current_code", "output_format"]
                                + (["scope"] if scope else [])),
        )
        custom_boost = (spec.get("prompts") or {}).get("generation_boost")
        if custom_boost is not None:
            boost = skills_mod.substitute(str(custom_boost), variables)
            return (prompt + "\n\n" + boost) if boost.strip() else prompt
        tier = detect_tier(self.orchestrator.active_config)
        return prompt + "\n\n" + generation_boost(tier, self._code_lang)

    def _target_size(self, spec: Dict[str, Any]) -> int:
        target = str((spec.get("data") or {}).get("score_target", ""))
        if not target:
            return 0
        p = Path(target)
        if not p.is_absolute():
            p = self.project.path / p
        try:
            return p.stat().st_size
        except Exception:
            return 0

    def _best_ratio(self, spec: Dict[str, Any], best_metrics: Dict[str, Any]) -> str:
        size = best_metrics.get("compressed_size")
        orig = self._target_size(spec)
        if size is None or orig <= 0:
            return "N/A"
        try:
            return f"{float(size) / orig:.9f}"
        except (TypeError, ValueError):
            return "N/A"

    def _last_memo(self) -> str:
        d = self.memory.memos_dir
        if not d.exists():
            return ""
        files = sorted(d.glob("gen_*.md"))
        if not files:
            return ""
        try:
            return files[-1].read_text(encoding="utf-8")
        except Exception:
            return ""

    # ======================================================================
    # result handling (SELECT)
    # ======================================================================

    def _on_result(self, msg: Dict[str, Any]) -> None:
        result = msg.get("result", {})
        job_id = msg.get("job_id")
        job = None
        gen = None
        with self._lock:
            for g, j in list(self._in_flight.items()):
                if j.get("job_id") == job_id:
                    job = j
                    gen = g
                    self._in_flight.pop(g, None)
                    break
        # Dashboard cards: remember the worker's final metrics/outcome.
        self.pool.set_worker_result(msg.get("worker_id"), result)
        if gen is None:
            self._journal_remove(job_id)
            return
        try:
            self._apply_result(gen, job, result)
        except Exception as e:
            self._log(f"result handling error gen {gen}: {e}")
        finally:
            self._journal_remove(job_id)

    def _active_score_type(self) -> tuple:
        """Return (key, type_spec) for the project's active score type."""
        spec = self.project.spec
        scores = spec.get("scores") or {}
        types = scores.get("types") or {}
        active = scores.get("active")
        if active and active in types:
            return active, types[active]
        from .scores import synthesize_score_type
        return "weighted_composite", synthesize_score_type(spec.get("metrics", {}))

    def _apply_result(self, gen: int, job: Dict[str, Any], result: Dict[str, Any]) -> None:
        spec = self.project.spec
        schema = spec.get("metrics", {})
        baseline = bool(job and job.get("baseline"))
        reeval = bool(job and job.get("baseline_reeval"))
        if reeval:
            # The queued re-evaluation landed (or failed) — allow the next
            # baseline change to queue another one.
            self._baseline_reeval_pending = False
        ok = bool(result.get("ok"))
        metrics = result.get("metrics", {})
        outcome = result.get("outcome", "unknown")
        # GEN TIME: the time the AI took to WRITE this generation — the LLM
        # stream duration, stamped in the producer and carried through the
        # job.  None when no AI wrote the candidate (custom-code submit,
        # baseline): the table shows '--', never a fake pipeline number.
        gen_time = job.get("gen_time") if job else None

        if not ok:
            # Candidate fallback: the LATEST block failed to build AND the
            # deterministic autofix was exhausted (no fixes applied) — try
            # the PREVIOUS candidate block instead of throwing the generation
            # away.  The model often writes a working program in an earlier
            # block while the final one is a truncated/broken attempt.  Only
            # the build stage triggers the fallback (a verify/score failure
            # means the candidate IS valid code, just not good enough).
            if (outcome == "build_fail" and not baseline
                    and not result.get("build_fixes")
                    and self._try_next_candidate(gen, job)):
                return
            entry = {"generation": gen, "outcome": outcome, "gen_time": gen_time, "detail": result.get("reason", "")[:800]}
            # Autofix observability: a generation that ran the deterministic
            # fixer but still failed must record HOW MANY turns it burned,
            # or the failure looks like a plain compile error and the sweep
            # can't tell "autofix worked and helped elsewhere" from "autofix
            # ground away and lost".  The fixes list is only surfaced on the
            # success path otherwise.
            fixes = result.get("build_fixes") or []
            if fixes and outcome == "build_fail":
                entry["detail"] = f"AUTOFIX[{len(fixes)} turn(s): {', '.join(str(x) for x in fixes)[:160]}] {entry['detail']}"
            if baseline and not self.state.best.get("fitness"):
                entry["detail"] = "BASELINE FAILED: " + entry["detail"]
            elif reeval:
                entry["detail"] = "BASELINE RE-EVALUATION FAILED: " + entry["detail"]
            # Share shareable build/verify/score failures so same-code
            # siblings inherit them without re-running the same work.
            if outcome in _SHARED_FAIL_OUTCOMES:
                self._publish_shared(gen, job, result)
            self.state.append_history(entry)
            self.state.save()
            self.results.append({**{"generation": gen, "outcome": outcome, "gen_time": gen_time}, **metrics})
            self._emit_state()
            self._log(f"gen {gen}: {outcome} ({result.get('stage')})")
            self._maybe_llm_repair(gen, job, result, baseline)
            return

        # Share the valid candidate with sibling projects that edit the same
        # code under the same hashtag.  Their own constraints/goals decide
        # whether it becomes useful there.
        self._publish_shared(gen, job, result)
        # HARD CONSTRAINTS: a metric with a `constraint` REJECTS the
        # candidate outright — no fitness weighting compensates. This is
        # where "without changing the output" is enforced, not begged.
        from .scores import check_constraints
        violations = check_constraints(metrics, schema)
        if violations:
            self.state.append_history({"generation": gen, "outcome": "constraint_violated",
                                       "gen_time": gen_time, "detail": "; ".join(violations)})
            self.state.save()
            self.results.append({**{"generation": gen, "outcome": "constraint_violated", "gen_time": gen_time}, **metrics})
            self._emit_state()
            self._log(f"gen {gen}: constraint_violated {'; '.join(violations)}")
            return

        score_key, score_type = self._active_score_type()
        # Two-stage scoring: when any score step declares stage "confirm",
        # selection uses the CONFIRM metrics (the robust measurement) — the
        # screen metrics still appear in results/telemetry but never crown a
        # champion on screen-noise alone.
        sel_metrics = result.get("confirm_metrics") or metrics
        if sel_metrics:
            fitness = evaluate_score_type(sel_metrics, score_type)
        else:
            fitness = evaluate_score_type(metrics, score_type)
        if fitness is None:
            self.state.append_history({"generation": gen, "outcome": "no_score", "gen_time": gen_time, "detail": f"missing metrics for score '{score_key}': {str(metrics)[:300]}"})
            self.state.save()
            self._emit_state()
            return

        if job and job.get("gen_dir"):
            self._write_diff_summary(
                Path(job["gen_dir"]),
                str(Path(job["gen_dir"]) / f"candidate{self._code_ext}"))
        self._maybe_prune_runs()

        best_f = self.state.best.get("fitness")
        # hysteresis >= 1: 1 = any strict improvement; >1 requires beating
        # the champion by that factor.  Values < 1 are always wrong (they
        # accept WORSE results as improvements) — clamp defensively.
        hysteresis = max(1.0, float((spec.get("select") or {}).get("hysteresis", 1.0001)))
        direction = score_type.get("direction", "higher")
        if best_f is None:
            improved = True
        elif reeval:
            # Baseline re-evaluation: the champion was measured against the
            # OLD baseline — the re-evaluated baseline IS the comparison
            # point by definition, regardless of its fitness vs the stale
            # champion.
            improved = True
        elif direction == "lower":
            improved = fitness < float(best_f) / hysteresis
        else:
            improved = fitness > float(best_f) * hysteresis

        entry = {
            "generation": gen,
            "outcome": "baseline_reeval" if reeval and improved else ("ok" if improved else "valid"),
            "detail": (("BASELINE RE-EVALUATED " if reeval else "")
                       + f"fitness={fmt_num(fitness)} " + " ".join(f"{k}={fmt_num(v)}" for k, v in metrics.items())),
            "fitness": fitness,
            "metrics": metrics,
            "gen_time": gen_time,
        }
        if job and job.get("shared_from"):
            shared_from = job["shared_from"]
            entry["shared_from"] = shared_from
            entry["detail"] = (
                f"SHARED[{shared_from.get('project')}/gen"
                f"{shared_from.get('generation')}] " + entry["detail"])
        fixes = result.get("build_fixes") or []
        if fixes:
            entry["detail"] = "AUTOFIX[" + ", ".join(fixes) + "] " + entry["detail"]
        # Skill scoreboard — per (model, skill):
        #  one-shot = passed the pipeline with NO corrective loop
        #             (no autofix, no LLM repair) on the first try;
        #  win      = this generation became the champion.
        gen_sid = self._gen_server.get(gen)
        repaired = bool(job and job.get("repaired"))
        if gen_sid and not fixes and not repaired:
            self.orchestrator.record_outcome(gen_sid, "generation", "oneshot")
        if repaired:
            rsid = self._repair_server.get(gen)
            if rsid:
                self.orchestrator.record_outcome(rsid, "llm_repair", "oneshot")
                self.orchestrator.record_outcome(rsid, "llm_repair", "win")
        self.state.append_history(entry)

        if improved:
            if gen_sid:
                self.orchestrator.record_outcome(gen_sid, "generation", "win")
            code = ""
            if job:
                cand = Path(job["gen_dir"]) / f"candidate{self._code_ext}"
                if cand.exists():
                    code = cand.read_text(encoding="utf-8")
            champion_path = self.project.best_dir / f"program{self._code_ext}"
            champion_path.parent.mkdir(parents=True, exist_ok=True)
            if code:
                champion_path.write_text(code, encoding="utf-8")
                # Legacy parity: verify the champion write landed intact —
                # a torn write here would silently poison every later diff.
                try:
                    if champion_path.read_text(encoding="utf-8") != code:
                        self._log("WARNING: champion write verification failed — re-writing")
                        champion_path.write_text(code, encoding="utf-8")
                except Exception as e:
                    self._log(f"WARNING: champion write read-back failed: {e}")
            self.state.set_best({
                "fitness": fitness,
                "metrics": metrics,
                "code_path": str(champion_path),
                "artifact": result.get("artifact"),
                "generation": gen,
            })
            self.state.save()
            self.results.append({**{"generation": gen, "outcome": "NEW_BEST", "fitness": fitness, "gen_time": gen_time}, **metrics})
            self._notify_best(gen, fitness, metrics, schema,
                              generated=not (baseline or reeval))
            # lessons (spec-driven)
            if _skill_enabled(spec, "lessons"):
                self._generate_lesson(gen, code or "", metrics, result)
            self._maybe_deepwork()
            what = "baseline re-evaluated — " if reeval else "baseline — " if baseline else ""
            self._log(f"gen {gen}: {what}NEW BEST fitness={fmt_num(fitness)}")
        else:
            self.state.save()
            self.results.append({**{"generation": gen, "outcome": "valid", "fitness": fitness, "gen_time": gen_time}, **metrics})
            self._log(f"gen {gen}: valid fitness={fmt_num(fitness)} (best {fmt_num(best_f)})")

        # Only now is the champion known: a goal is a property of the
        # project's BEST result, so a lucky non-champion candidate must not
        # end the run.
        self._check_goal(gen)

    def set_max_candidates(self, n: Optional[int] = None) -> int:
        """Effective candidate-fallback cap (KAI/API AUTOFIX candidates).
        None = keep current. 1 = single-block extraction (old behavior)."""
        if n is not None:
            self._max_candidates = max(1, int(n))
        return self._max_candidates

    def set_autofix_settings(self, max_tries: Optional[int] = None,
                             repair_max: Optional[int] = None) -> Dict[str, Any]:
        """Per-run compile-loop knobs (KAI AUTOFIX): deterministic autofix
        turn cap and LLM repair attempt cap for THIS engine. None = keep
        the current value. repair_max 0 = LLM repair OFF (deterministic
        autofix only, then fail)."""
        if max_tries is not None:
            self._autofix_settings["max_tries"] = max(1, int(max_tries))
        if repair_max is not None:
            self._autofix_settings["repair_max"] = max(0, int(repair_max))
        return dict(self._autofix_settings)

    def _autofix_effective(self) -> Dict[str, int]:
        """Effective compile-loop caps: KAI AUTOFIX override > project
        engine.autofix > config autofix > built-in defaults."""
        cfg = self.orchestrator.cfg
        af = cfg.data.get("autofix") or {}
        spec_af = (self.project.spec.get("engine") or {}).get("autofix") or {}
        max_tries = self._autofix_settings.get("max_tries")
        if max_tries is None:
            max_tries = spec_af.get("tries")
        if max_tries is None:
            max_tries = int(af.get("max_tries", 5) or 5)
        repair = self._autofix_settings.get("repair_max")
        if repair is None:
            repair = spec_af.get("repair")
        if repair is None:
            repair = int(af.get("llm_repair_max", 3) or 3)
        return {
            "max_tries": max(1, int(max_tries)),
            "repair_max": max(0, int(repair)),
        }

    def _maybe_llm_repair(self, gen: int, job: Optional[Dict[str, Any]],
                          result: Dict[str, Any], baseline: bool) -> None:
        """Gate for the LAST-RESORT autofix layer — the compile loop.

        Fires only when ALL of: build failed; the deterministic fixer was
        engaged (mode != off) and exhausted (no fixes applied or fixes did
        not help); the generation's repair attempts are still under the
        cap (engine override / config autofix.llm_repair_max — flag on =
        deterministic autofix + LLM repair in a bounded loop; flag off or
        cap 0 = deterministic autofix only, then fail); the global
        autofix.llm_repair switch is on; and the run was not the sacred
        baseline.
        """
        if baseline:
            return
        if result.get("outcome") != "build_fail":
            return
        if result.get("build_fixes"):
            return  # deterministic fixer still making progress
        if job is None:
            return
        try:
            from .autofix import resolve_mode
            if resolve_mode(self.project.spec) == "off":
                return
            cfg = self.orchestrator.cfg
            if not (cfg.data.get("autofix") or {}).get("llm_repair", True):
                return
            max_attempts = self._autofix_effective()["repair_max"]
        except Exception:
            return
        if max_attempts <= 0:
            return
        used = self._llm_repair_count.get(gen, 0)
        if used >= max_attempts:
            return
        self._llm_repair_count[gen] = used + 1
        threading.Thread(target=self._llm_repair_run, args=(gen, job, result),
                         daemon=True).start()
    def _llm_repair_run(self, gen: int, job: Dict[str, Any],
                        result: Dict[str, Any]) -> None:
        """One guarded LLM repair pass: rewrite the candidate, re-run the
        FULL pipeline. Hardcoded guardrails: danger scan, length cap,
        only the candidate file is touched, repaired code still passes
        build+verify+score with the project's own timeout/memory limits."""
        try:
            gen_dir = Path(job["gen_dir"])
            cand = gen_dir / f"candidate{self._code_ext}"
            if not cand.exists():
                return
            source = cand.read_text(encoding="utf-8", errors="replace")
            stderr = str(result.get("stderr_tail") or result.get("reason") or "")[-3000:]
            from .promptlib import repair_prompt
            prompt = repair_prompt(
                lang=self._code_lang,
                goal=str((self.project.spec.get("prompts") or {}).get("goal") or "")[:400],
                source=source,
                stderr=stderr,
            )
            reply, rsid = self.orchestrator.request_stream(
                prompt, pipeline_id=gen, min_tier="small", max_retries=1,
                skill="llm_repair")
            fixed = skills_mod.extract_code(reply, self._code_lang)
            if not fixed or fixed.strip() == source.strip():
                self._log(f"gen {gen}: LLM repair produced no change — dropping")
                return
            bad = skills_mod.find_dangerous(fixed, self._code_lang, allow=self._danger_allowlist())
            if bad:
                self._log(f"gen {gen}: LLM repair REJECTED by guardrails: {bad}")
                return
            repair_limit = max(30000, int((self.project.spec.get("data") or {}).get("code_char_limit", 30000) or 30000))
            if len(fixed) > repair_limit:
                self._log(f"gen {gen}: LLM repair REJECTED: {len(fixed)} chars (> {repair_limit} cap)")
                return
            cand.write_text(fixed, encoding="utf-8")
            self._repair_server[gen] = rsid
            (gen_dir / "repair.txt").write_text(
                f"LLM last-resort repair (gen {gen}):\n{stderr}\n", encoding="utf-8")
            self.state.append_history({"generation": gen, "outcome": "llm_repair",
                                       "detail": "last-resort LLM repair applied — pipeline re-queued"})
            self.state.save()
            self.results.append({"generation": gen, "outcome": "llm_repair"})
            self._emit_state()
            self._submit(gen, str(cand), gen_dir, baseline=bool(job.get("baseline")),
                         gen_time=job.get("gen_time"), repaired=True)
            self._log(f"gen {gen}: LLM repair applied — candidate rewritten, pipeline re-queued")

        except Exception as e:
            self._log(f"gen {gen}: LLM repair failed: {e}")

    def _notify_best(self, gen: int, fitness: float, metrics: Dict[str, float],
                     schema: Dict[str, Any], generated: bool = True) -> None:
        """Announce a new champion — but only one the run GENERATED.

        A baseline or a baseline re-eval is the pipeline verifying code the
        run did not produce: calling that a "new best" tells the user the
        engine improved when nothing was generated.  Nothing is pinned
        either — a pin outlives the news it pointed at.
        """
        if generated:
            # The project name goes on top: a pool-wide channel carries news
            # from every project, so "NEW BEST (gen 262)" alone said nothing
            # about WHICH run improved.
            lines = [f"🏆 NEW BEST — {self.project.name or self.project.id} (gen {gen}): "
                     f"fitness={fmt_num(fitness)}"]
            for key, ms in schema.items():
                if key in metrics:
                    lines.append(f"  {key} = {fmt_num(metrics[key])} {ms.get('unit', '')}")
            send_message("\n".join(lines))
        # GitHub upload (project-level)
        gh = (self.project.spec.get("github") or {})
        if gh.get("enabled"):
            try:
                from .github import upload_best
                code = Path(self._champion_path()).read_bytes()
                readme = self._readme_text(gen, fitness, metrics)
                upload_best(gh, code, readme, gen)
            except Exception as e:
                self._log(f"github upload failed: {e}")

    def _readme_text(self, gen: int, fitness: float, metrics: Dict[str, float]) -> str:
        spec = self.project.spec
        tpl = (spec.get("github") or {}).get("readme_template") or "# Best result\n\n- **Generation:** {gen}\n- **Fitness:** {fitness}\n{metrics}"
        rows = "\n".join(f"- **{k}:** {fmt_num(v)}" for k, v in metrics.items())
        return tpl.replace("{gen}", str(gen)).replace("{fitness}", fmt_num(fitness)).replace("{metrics}", rows)

    # -- goals -------------------------------------------------------------
    def goal_status(self) -> Dict[str, Any]:
        """Snapshot of the project's goal ({} when it has none)."""
        return self.state.goal_snapshot()

    def _check_goal(self, gen: int) -> None:
        """Fire the project's goal actions once its champion meets the goal.

        Called after every applied evaluation (baseline included), so a
        project whose baseline already satisfies its goal stops instead of
        burning generations to rediscover it.  The condition is latched by
        goal SIGNATURE: it fires once (stop + one ping) and stays quiet
        while the goal keeps holding; editing the goal re-arms it.
        """
        goal = (self.project.spec or {}).get("goal") or {}
        if not goals_mod.when_of(goal):
            return
        sig = goals_mod.signature(goal)
        if self.state.goal_met(sig):
            return
        best = self.state.best or {}
        met = goals_mod.evaluate(goal, best.get("metrics") or {}, best.get("fitness"), gen)
        if not met:
            return
        actions = goals_mod.actions_of(goal)
        detail = goals_mod.describe(met)
        self.state.set_goal_met(sig, met, detail)
        self.state.append_history({
            "generation": met["generation"],
            "outcome": "goal_met",
            "detail": f"goal met: {detail}" + (f" — actions: {', '.join(actions)}" if actions else ""),
        })
        self.state.save()
        self._log(f"gen {met['generation']}: GOAL MET — {detail}"
                  + (f" ({', '.join(actions)})" if actions else ""))
        if goals_mod.PING in actions:
            self._ping_goal(met, actions)
        if goals_mod.TELEGRAM in actions:
            self._telegram_goal(goal, met, actions)
        if goals_mod.STOP in actions:
            self._log("goal reached — stopping the project (it does not resume on the next start)")
            self.stop()

    def _goal_context(self, met: Dict[str, Any], actions: List[str]) -> Dict[str, Any]:
        """Values a goal message can interpolate ({placeholders})."""
        best = self.state.best or {}
        g = met.get("generation")
        # The recorded moment the goal fired (not "now"): a re-sent or
        # delayed message must say the same date it did the first time.
        try:
            ts = float((self.state.data.get("goal") or {}).get("met_at") or 0) or time.time()
        except (TypeError, ValueError):
            ts = time.time()
        metrics = best.get("metrics") or {}
        fit = best.get("fitness")

        def num(v: Any) -> str:
            """3.0 → '3', 3.5 → '3.5' — what a human would have typed in the
            message, not '3.00000'."""
            try:
                return f"{float(v):g}"
            except (TypeError, ValueError):
                return "" if v is None else str(v)

        return {
            "project": self.project.name or self.project.id,
            "project_id": self.project.id,
            "metric": met.get("metric", ""),
            "op": met.get("op", ""),
            "value": num(met.get("value")),
            "seen": num(met.get("seen")),
            "goal": f"{met.get('metric')} {met.get('op')} {num(met.get('value'))}",
            "generation": g if g is not None else "",
            "date": time.strftime("%Y-%m-%d", time.localtime(ts)),
            "time": time.strftime("%H:%M", time.localtime(ts)),
            "datetime": time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)),
            "fitness": fmt_num(fit) if fit is not None else "",
            "metrics": " ".join(f"{k}={fmt_num(v)}" for k, v in metrics.items()),
            "detail": goals_mod.describe(met),
            "actions": ", ".join(actions),
        }

    def _goal_attachment_paths(self, goal: Any, gen: Any) -> List[Any]:
        """Requested attachments that actually exist (missing ones are
        skipped, never fatal — the message matters more than the files)."""
        wanted = goals_mod.attachments_of(goal)
        if not wanted:
            return []
        runs = getattr(self.project, "runs_dir", None)
        gen_dir = (runs / f"gen_{int(gen):06d}") if (runs is not None and gen) else None
        by_name = {
            "champion": self._champion_path(),
            "llm_output": (gen_dir / "llm_raw.txt") if gen_dir else None,
            "prompt": (gen_dir / "prompt.txt") if gen_dir else None,
        }
        out = []
        for name in wanted:
            p = by_name.get(name)
            try:
                if p and Path(p).is_file():
                    out.append((name, Path(p)))
            except OSError:
                continue
        return out

    def _telegram_goal(self, goal: Any, met: Dict[str, Any], actions: List[str]) -> None:
        """Send the user's custom goal message (with optional attachments).

        Deliberately quiet on failure: a goal that stops a project must never
        be taken down by a notification problem — the log line and the
        history row already recorded the truth.
        """
        try:
            text = goals_mod.render_message(
                goals_mod.message_template(goal), self._goal_context(met, actions))
            resp = send_message(text)
            if resp is None:
                self._log("goal telegram message skipped (telegram not configured)")
            elif not resp.get("ok"):
                self._log(f"goal telegram message rejected: {str(resp.get('description'))[:120]}")
            else:
                self._log("goal telegram message sent")
                for name, path in self._goal_attachment_paths(goal, met.get("generation")):
                    ok = send_file(str(path), caption=f"{self.project.id} · {name}")
                    self._log(f"  attachment {name}: {'sent' if ok else 'failed'} ({path.name})")
        except Exception as e:
            self._log(f"goal telegram message failed: {e}")

    def _ping_goal(self, met: Dict[str, Any], actions: List[str]) -> None:
        """Report a met goal on the notification channel (Telegram when it
        is enabled — the engine log line already fired unconditionally)."""
        lines = [f"🎯 GOAL MET — {self.project.name or self.project.id} (gen {met['generation']})",
                 f"  {goals_mod.describe(met)}"]
        best = self.state.best or {}
        if best.get("fitness") is not None:
            lines.append(f"  champion fitness {fmt_num(best['fitness'])}")
        if goals_mod.STOP in actions:
            lines.append("  project stopped")
        try:
            resp = send_message("\n".join(lines))
            if resp and resp.get("ok"):
                pin_message(resp["result"]["message_id"])
        except Exception as e:
            self._log(f"goal ping failed: {e}")

    # ======================================================================
    # deepwork + lessons
    # ======================================================================

    def _maybe_deepwork(self) -> None:
        _dw = (self.project.spec.get("skills") or {}).get("deepwork")
        spec = _dw if isinstance(_dw, dict) else {}
        if not spec.get("enabled"):
            return
        every = int(spec.get("every", 5))
        gen = self.state.generation
        if gen - self._deepwork_last < every:
            return
        if len(self.results.read()) < int(spec.get("min_rows", 5)):
            return
        self._deepwork_last = gen
        t = threading.Thread(target=self._run_deepwork, args=(gen,), daemon=True)
        t.start()

    def _run_deepwork(self, gen: int) -> None:
        try:
            from . import skills as sk
            # The ONLY capabilities the agent gets, by name — the loop can
            # never execute anything else. Every one of them only reads
            # project-local data.
            tools = {
                "LIST": lambda args: self._deepwork_list(args),
                "READ": lambda args: self._deepwork_read(args),
                "DIFF": lambda args: self._deepwork_diff(args),
                "PANDAS": lambda args: self.results.query(args),
                "LESSON": lambda args: self._deepwork_lesson(args),
                "MEMO": lambda args: self._deepwork_memo(args),
            }
            prompt = sk.DEFAULT_DEEPWORK_PROMPT.replace("{project_name}", self.project.name)
            briefing = self._deepwork_briefing()
            prompt = prompt.replace("{briefing}", briefing)

            def req(prompt_text: str) -> str:
                # templated=True: deepwork is a multi-turn roll-your-own
                # loop (it appends "Assistant: ..." turns); the server must
                # not re-frame each turn in the chat template.
                out, sid = self.orchestrator.request_stream(
                    prompt_text, skill="deepwork", templated=True)
                self._deepwork_sid = sid
                return out

            agent = sk.DeepworkAgent(prompt, tools, req)
            memo = agent.run()
            self.memory.save_memo(gen, memo)
            if getattr(self, "_deepwork_sid", None):
                self.orchestrator.record_outcome(self._deepwork_sid, "deepwork", "oneshot")
            self._log(f"deepwork memo saved (gen {gen}, {len(memo)} chars)")
        except Exception as e:
            self._log(f"deepwork failed: {e}")

    @staticmethod
    def _gen_token(args: str) -> str:
        """Extract a generation token from a command's arguments, tolerant
        of small-model mistakes: '42', 'gen 42', 'gen_000042', 'the winner
        42', trailing punctuation. NEVER a path — only gen numbers pass."""
        for part in (args or "").split():
            tok = part.strip(".,;:!?\"'()[]{}")
            if re.fullmatch(r"(?:gen_?)?\d+", tok, re.IGNORECASE):
                return tok
        return ""

    def _gen_dir(self, token: str) -> Optional[Path]:
        """Resolve a generation token to its run folder, strictly: a token
        is a generation number or nothing — path tricks never escape the
        runs dir."""
        token = self._gen_token(token)
        if not token:
            return None
        if token.lower().startswith("gen_"):
            token = token[4:]
        elif token.lower().startswith("gen"):
            token = token[3:]
        if not token.isdigit():
            return None
        gen_dir = self.project.runs_dir / f"gen_{int(token):06d}"
        if gen_dir.exists():
            return gen_dir
        bare = self.project.runs_dir / token
        return bare if bare.exists() else None

    def _deepwork_list(self, args: str) -> str:
        rows = self.results.read()
        if not rows:
            return "ERROR: results store empty"
        n = 10
        for part in (args or "").split():
            if part.strip(".,;:!?\"'()[]{}").isdigit():
                n = int(part.strip(".,;:!?\"'()[]{}"))
                break
        _key, score_type = self._active_score_type()
        return skills_mod.format_top_rows(
            rows, n,
            higher_is_better=str(score_type.get("direction", "higher")).lower() != "lower")

    def _deepwork_read(self, args: str) -> str:
        gen_dir = self._gen_dir(args)
        if gen_dir is None:
            return f"ERROR: no run folder for generation '{self._gen_token(args) or args.strip()}'"
        src = skills_mod.find_candidate_source(gen_dir, self._code_ext)
        if src is None:
            names = ", ".join(sorted(p.name for p in gen_dir.iterdir() if p.is_file())[:12])
            return f"ERROR: no source file in {gen_dir.name} (folder has: {names or 'nothing'})"
        try:
            return src.read_text(encoding="utf-8", errors="replace")[:25000]
        except Exception as e:
            return f"ERROR: cannot read {src.name}: {e}"

    def _deepwork_diff(self, args: str) -> str:
        gen_dir = self._gen_dir(args)
        if gen_dir is None:
            return f"ERROR: no run folder for generation '{self._gen_token(args) or args.strip()}'"
        src = skills_mod.find_candidate_source(gen_dir, self._code_ext)
        if src is None:
            return f"ERROR: no source file in {gen_dir.name}"
        champ = (self.state.best or {}).get("code_path")
        if not champ or not Path(champ).exists():
            return "ERROR: no champion source to diff against"
        try:
            a = Path(champ).read_text(encoding="utf-8", errors="replace").splitlines()
            b = src.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception as e:
            return f"ERROR: cannot read sources: {e}"
        head = [f"gen {gen_dir.name} vs champion ({Path(champ).name}):"]
        stats = load_json(gen_dir / "diff.json", None)
        if isinstance(stats, dict):
            head.append(f"  +{stats.get('added_lines', '?')}/"
                        f"-{stats.get('removed_lines', '?')} lines "
                        f"(changed {stats.get('changed_lines', '?')})")
        diff = "\n".join(difflib.unified_diff(
            a, b, fromfile="champion", tofile=gen_dir.name, lineterm=""))[:8000]
        return "\n".join(head) + "\n" + (diff or "(no differences — identical to the champion)")

    def _deepwork_lesson(self, args: str) -> str:
        p = self.project.path / "lessons.txt"
        try:
            return p.read_text(encoding="utf-8")[:5000] if p.exists() else \
                "NO LESSON — none written yet for this project"
        except Exception as e:
            return f"ERROR: cannot read lessons: {e}"

    def _deepwork_memo(self, args: str) -> str:
        token = self._gen_token(args)
        if token.lower().startswith("gen_"):
            token = token[4:]
        elif token.lower().startswith("gen"):
            token = token[3:]
        try:
            return self.memory.load_memo(int(token))
        except Exception:
            return f"NO MEMO for generation '{token or args.strip()}'"

    def _deepwork_briefing(self) -> str:
        """A complete, self-contained brief: what the project is, how it is
        scored (the acceptance criteria), the champion, and the recent
        history — generic over ANY project's metrics and rows."""
        spec = self.project.spec or {}
        out = [f"Project: {self.project.name} (language: {spec.get('language', 'unknown')})"]
        if spec.get("description"):
            out.append(f"Goal: {spec['description']}")
        schema = spec.get("metrics") or {}
        if schema:
            out.append("Metric schema (how generations are scored):")
            for k, v in schema.items():
                out.append(f"  {k}: {v.get('direction', '?')} is better, weight {v.get('weight', '?')}")
        best = self.state.best or {}
        if best.get("metrics"):
            out.append(f"Champion: gen {best.get('generation')}, "
                       f"metrics {best.get('metrics')}, fitness {best.get('fitness')}")
        rows = self.results.read()
        if not rows:
            out.append("(no results yet)")
            return "\n".join(out)
        scored = sum(1 for r in rows if str(r.get("fitness", "") or "").strip() != "")
        out.append(f"{len(rows)} generations recorded, {scored} scored. Last 10:")
        for r in rows[-10:]:
            bits = " ".join(f"{k}={r[k]}" for k in r
                            if k != "generation" and str(r.get(k, "")).strip())
            out.append(f"  gen {r.get('generation')}: {bits or '(no data)'}")
        return "\n".join(out)

    def _generate_lesson(self, gen: int, code: str, metrics: Dict[str, float], result: Dict[str, Any]) -> None:
        try:
            template_path = self.project.prompts_dir / "lesson.md"
            if not template_path.exists():
                return
            template = template_path.read_text(encoding="utf-8")
            prompt = (template
                      .replace("{{CODE_SNIPPET}}", code[:25000])
                      .replace("{{SCORE}}", f"{metrics}")
                      .replace("{{OUTPUT}}", str(result.get("stdout_tail", ""))[:2000]))
            lesson, lsid = self.orchestrator.request_stream(prompt, skill="lesson")
            self.memory.save_lesson(lesson)
            self.orchestrator.record_outcome(lsid, "lesson", "oneshot")
            self._log(f"lesson saved (gen {gen})")

        except Exception as e:
            self._log(f"lesson generation failed: {e}")

    # ======================================================================
    # plumbing
    # ======================================================================

    def _pump_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.pool.pump()
            except Exception:
                pass
            self._check_drain()
            time.sleep(0.2)

    def _check_drain(self) -> None:
        """PAUSING -> PAUSED once every in-flight unit has finished:
        no LLM streams, no producer mid-cycle, no worker evaluations."""
        if self.engine_state != STATE_PAUSING:
            return
        with self._lock:
            busy = self._active_generations > 0 or bool(self._in_flight)
        if busy or self.sessions.iter_active():
            return
        self._set_state(STATE_PAUSED)
        self._log("pause complete — system paused")

    def _on_progress(self, msg: Dict[str, Any]) -> None:
        if self.events.on_worker:
            self.events.on_worker(msg)

    def _emit_state(self) -> None:
        if self.events.on_state:
            self.events.on_state(self.project.id)

    def _log(self, msg: str) -> None:
        ts = time.strftime("[%Y-%m-%d][%H:%M:%S]")
        line = f"{ts} {msg.lower()}"
        self._last_log.append(line)
        if len(self._last_log) > 500:
            self._last_log = self._last_log[-500:]
        print(line)
        if self.events.on_log:
            self.events.on_log(line)

    def set_prompt_override(self, content: str) -> None:
        self.prompt_override = content
        self.prompt_override_active = bool(content and content.strip())
        self._log("prompt override " + ("active" if self.prompt_override_active else "cleared"))

    def clear_prompt_override(self) -> None:
        self.prompt_override = None
        self.prompt_override_active = False
        self._log("prompt override cleared")

    # ======================================================================
    # GUI-facing snapshot + controls
    # ======================================================================

    def snapshot(self) -> Dict[str, Any]:
        schema = self.project.spec.get("metrics", {})
        best = self.state.best
        goodness = metric_goodness(best.get("metrics", {}), schema, self.state.baselines) if best.get("metrics") else {}
        score_key, score_type = self._active_score_type()
        scores_cfg = self.project.spec.get("scores") or {}
        types = scores_cfg.get("types") or {}
        if not types:
            types = {"weighted_composite": score_type}
        spec_file = self.project.path / "project.json"
        spec_revision = file_sha256(spec_file)[:12] if spec_file.exists() else None
        return {
            "project_id": self.project.id,
            "project_name": self.project.name,
            "state": self.state.snapshot(),
            "engine_state": self.engine_state,
            "engine_error": self._startup_error,
            "generating": self.is_generating,
            "metrics_schema": schema,
            "metric_goodness": goodness,
            "scores": {"active": score_key, "types": types},
            "workers": self.pool.list_workers(),
            "parallel_gens": self._parallel_gens,
            "max_parallel": self._max_parallel,
            "reserve": self._reserve,
            "max_workers": self._max_workers,
            "reserve_workers": self._reserve_workers,
            "llm": self.orchestrator.status(),
            "guardrails": self._guardrail_status(),
            "sessions": self.sessions.snapshot(),
            "logs": self._last_log[-80:],
            "spec_revision": spec_revision,
            "autofix": self._autofix_effective(),
            "valid_rate": self._valid_rate(),
            "fuzzy_top_n": self._fuzzy_top_n,
        }

    def _guardrail_status(self) -> Dict[str, Any]:
        from .guardrails import guardrail_state
        st = guardrail_state()
        st["project_enabled"] = bool((self.project.spec.get("guardrails") or {}).get("enabled", True))
        return st

    def add_worker(self) -> Dict[str, Any]:
        return self.pool.add_worker()

    def remove_worker(self, worker_id: int, kill: bool = False) -> bool:
        return self.pool.remove_worker(worker_id, kill=kill)

    def kill_worker(self, worker_id: int) -> bool:
        return self.pool.kill_worker(worker_id)

    def kill_worker_process(self, worker_id: int) -> bool:
        return self.pool.kill_worker_process(worker_id)

    def set_workers(self, n: int) -> int:
        """Runtime resource knob: resize the worker pool to exactly `n`
        processes (adds idle workers, or removes workers — a busy worker's
        in-flight job is re-queued, never lost). Returns the effective
        count."""
        eff = self.pool.set_count(n)
        self._worker_count = eff
        self._log(f"worker count: {eff}")
        return eff
