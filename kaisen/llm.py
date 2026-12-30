# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
# Licensed under the MIT License; see LICENSE.
"""LLM orchestration layer.

Model-agnostic: servers are configured in the general config (config.json
under `llm.servers`), can be added/removed live from the GUI, and are
selected for use via `llm.active_ids` (checkbox selection).

Server types:
  - "llama"   : llama.cpp /completion endpoint   {url, params}
  - "openai"  : OpenAI-compatible /chat/completions {base_url, model, api_key, params}
  - "remote"  : arbitrary {url, payload_template: "...{{PROMPT}}..."}

Behavior:
  - Per-server timeouts (connect/read/nodata) with a global default.
  - A server that fails is temporarily banned for the run; the pool falls
    back to the remaining active servers.
  - Per-server stats: requests, failures, avg seconds, tps — exposed to the
    GUI.
"""

from __future__ import annotations

import json
import queue
import re
import random
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests
from collections import Counter

from .config import FRAMEWORK_ROOT, FrameworkConfig, get_config
from .util import load_json, save_json

DEFAULT_PARAMS = {
    "n_predict": -1,
    # Legacy parity: no prompt-cache reuse — a stale slot cache is the
    # classic trigger for degenerate streams, and these prompts change
    # every generation anyway.
    "cache_prompt": False,
    "stream": False,
}

TIER_RANK = {"tiny": 0, "small": 1, "large": 2}

# Chat templates for raw /completion endpoints.  OpenAI-compatible servers
# (type "openai") apply the model's template SERVER-side; these client-side
# renderers exist for llama.cpp /completion and "remote" servers, where the
# raw prompt must already be in the model's native format.  `auto` infers
# the template from the configured model name.
CHAT_TEMPLATES = ("auto", "gptoss", "chatml", "qwen", "llama3", "llama2",
                  "gemma", "mistral", "deepseek", "none")


def _infer_chat_template(model: str) -> str:
    """Guess the native chat format from a model name.  Unknown names fall
    back to ChatML — the most common open format (Qwen, Phi, Yi, MiniCPM,
    Mistral v0.3+, and most frontier APIs)."""
    m = (model or "").lower()
    if "gpt-oss" in m or "gpt_oss" in m:
        return "gptoss"
    if "qwen" in m:
        return "qwen"
    if "gemma" in m:
        return "gemma"
    if "llama-3" in m or "llama3" in m or "llama_3" in m:
        return "llama3"
    if "llama-2" in m or "llama2" in m:
        return "llama2"
    if "mistral" in m or "mixtral" in m:
        return "mistral"
    if "deepseek" in m:
        return "deepseek"
    return "chatml"


def _chat_transcript(messages: List[Dict[str, str]], template: str = "auto") -> str:
    """Role-tagged conversation text for raw /completion servers, in the
    model's native format.  Assistant turns render so the final answer
    channel is the only one the model continues.  Ends with the token(s)
    that open the assistant role."""
    t = template if template in CHAT_TEMPLATES else "auto"
    if t == "auto":
        t = "chatml"
    msgs = list(messages)
    if not msgs or msgs[0].get("role") != "system":
        msgs.insert(0, {"role": "system",
                        "content": "You are KAISEN, an AI coding framework agent. You reply exactly as each task instructs."})
    role_map = {"system": "system", "user": "user", "assistant": "assistant"}

    def content(m: Dict[str, str]) -> str:
        return str(m.get("content", ""))

    if t == "gptoss":
        parts = []
        for m in msgs:
            role = role_map.get(str(m.get("role", "user")).lower(), "user")
            if role == "assistant":
                parts.append(f"<|start|>assistant<|channel|>final<|message|>{content(m)}<|end|>")
            else:
                parts.append(f"<|start|>{role}<|message|>{content(m)}<|end|>")
        parts.append("<|start|>assistant")
        return "\n".join(parts)

    if t == "chatml" or t == "qwen":
        parts = []
        for m in msgs:
            role = role_map.get(str(m.get("role", "user")).lower(), "user")
            parts.append(f"<|im_start|>{role}\n{content(m)}<|im_end|>\n")
        parts.append("<|im_start|>assistant\n")
        return "".join(parts)

    if t == "llama3":
        parts = ["<|begin_of_text|>"]
        for m in msgs:
            role = role_map.get(str(m.get("role", "user")).lower(), "user")
            parts.append(f"<|start_header_id|>{role}<|end_header_id|>\n\n{content(m)}<|eot_id|>")
        parts.append("<|start_header_id|>assistant<|end_header_id|>\n\n")
        return "".join(parts)

    if t == "llama2":
        # System is folded into the first user turn; assistant turns are
        # wrapped between [INST]...[/INST] pairs.
        system = next((m for m in msgs if m.get("role") == "system"), None)
        parts = ["<s>"]
        first_user_done = False
        for m in msgs:
            role = str(m.get("role", "user")).lower()
            if role == "system":
                continue
            if role == "assistant":
                parts.append(f"{content(m)} </s>")
            else:
                if not first_user_done and system:
                    body = f"<<SYS>>\n{content(system)}\n<</SYS>>\n\n{content(m)}"
                    first_user_done = True
                else:
                    body = content(m)
                parts.append(f"[INST] {body} [/INST]")
        return "".join(parts)

    if t == "gemma":
        # Gemma has no system role; fold it into the first user turn.
        system = next((m for m in msgs if m.get("role") == "system"), None)
        first_user = True
        parts = ["<bos>"]
        for m in msgs:
            role = str(m.get("role", "user")).lower()
            if role == "system":
                continue
            body = content(m)
            if first_user and system:
                body = f"{content(system)}\n\n{body}"
                first_user = False
            label = "model" if role == "assistant" else "user"
            parts.append(f"<start_of_turn>{label}\n{body}<end_of_turn>\n")
        parts.append("<start_of_turn>model\n")
        return "".join(parts)

    if t == "mistral":
        # Mistral v0.2: [INST] ... [/INST]; system folded into the first
        # user turn (v0.3+ uses ChatML — configure "chatml" for those).
        system = next((m for m in msgs if m.get("role") == "system"), None)
        first_user = True
        parts = []
        for m in msgs:
            role = str(m.get("role", "user")).lower()
            if role == "system":
                continue
            if role == "assistant":
                parts.append(f"{content(m)}</s>")
            else:
                body = f"{content(system)}\n\n{content(m)}" if first_user and system else content(m)
                first_user = False
                parts.append(f"[INST] {body} [/INST]")
        return "".join(parts)

    if t == "deepseek":
        # DeepSeek-V3/R1 native template: <｜begin▁of▁sentence｜>Role\n...<｜end▁of▁sentence｜>.
        role_map_ds = {"system": "System", "user": "User", "assistant": "Assistant"}
        parts = []
        for m in msgs:
            role = role_map_ds.get(str(m.get("role", "user")).lower(), "User")
            parts.append(f"<｜begin▁of▁sentence｜>{role}\n{content(m)}<｜end▁of▁sentence｜>\n")
        parts.append("# Assistant:\n")
        return "".join(parts)

    # none: plain concatenation with role prefixes — no template tokens.
    return "\n".join(f"{m.get('role', 'user')}: {content(m)}" for m in msgs) + "\nassistant:"


def _cap_predict(payload: Dict[str, Any], global_cfg: FrameworkConfig) -> Dict[str, Any]:
    """Cap unbounded output ONLY when the user asked for it.

    KAISEN must not impose a reasoning/output budget by default — a
    thinking model (Qwen, DeepSeek-R1, gpt-oss) legitimately emits
    thousands of reasoning tokens before the answer, and a default 8k cap
    truncates the thinking block (the reply never reaches `</think>` / the
    final channel, so the generation looks like no-code).  Call the model
    AS-IS: pass n_predict/max_tokens through untouched.  An explicit
    `llm.max_tokens` (or the server's own n_predict/max_tokens in params) is
    the ONLY thing that caps — a default of 0/None means "no framework cap;
    the server decides" (server context-window budget applies server-side).
    A degenerate stream is already rejected by the '?'-ratio guard in
    _consume_stream, so un-capping does not admit garbage."""
    if payload.get("n_predict") in (None, -1):
        cap = global_cfg.llm.get("max_tokens") or 0
        if cap and int(cap) > 0:
            payload["n_predict"] = max(1, int(cap))
    return payload

# gpt-oss (and other channel-style hybrid-reasoning models) emit their
# thinking in an "analysis" channel, then switch to the final answer with
# this marker.  llama.cpp servers configured with reasoning_format=none
# (the common default) deliver BOTH channels in `content` — so the model's
# reasoning would pollute the captured answer and burn the n_predict
# budget inside it.  We strip everything up to the LAST final-channel
# marker: what remains is exactly the answer the model committed to.
GPTOSS_FINAL_MARKER = "<|channel|>final<|message|>"


def strip_reasoning(text: str) -> str:
    """Drop the reasoning channel from a hybrid-reasoning model's reply.

    Handles two marker families (a reply carries either, not both):
      * gpt-oss `<|channel|>final<|message|>` — everything up to the LAST
        final-channel marker is thinking.
      * Qwen3 / DeepSeek-R1 `<think>...</think>` — the thinking block is
        dropped, leaving the answer.  An unclosed `<think>` (the model ran
        out of budget mid-thought) leaves nothing usable -> "".
    A reply with no reasoning marker (ordinary models) is returned
    unchanged.  The turn-closing `<|end|>` token is dropped too, so
    marker-scanning consumers (e.g. DeepworkAgent's CoT cut) never see a
    stray token."""
    if not text:
        return text
    if GPTOSS_FINAL_MARKER in text:
        seg = text.rsplit(GPTOSS_FINAL_MARKER, 1)[1]
        stripped = True
    elif "</think>" in text:
        seg = text.split("</think>", 1)[1]
        stripped = True
    elif "<think>" in text:
        # thinking opened but never closed — the whole reply is reasoning.
        return ""
    else:
        seg = text
        stripped = False
    seg = re.sub(r"\s*(<\|end\|>)\s*$", "", seg)
    return seg.lstrip() if stripped else seg

# --------------------------------------------------------------------------- #
# Process-wide server health
# --------------------------------------------------------------------------- #
class ServerHealth:
    """Reachability + ban state shared by EVERY orchestrator instance.

    Engines and suggest jobs each build their own
    ModelOrchestrator, but a dead (or slow) LLM endpoint is a fact about the
    endpoint, not about one orchestrator.  Sharing one record per server id
    means one discovery — crash, wrong key, recovery — propagates everywhere
    instead of each pipeline independently re-hammering the same broken
    server (the "half my generations fail" field pattern)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # None = unknown, True = reachable, False = unreachable.
        self._online: Optional[bool] = None
        self.banned_until: float = 0.0
        self.ban_kind: Optional[str] = None
        self.last_error: Optional[str] = None
        # In-flight slots live HERE, not on the Server object: `update_server`
        # rebuilds the Server in place, and streams started before the edit
        # release on the object they acquired.  A per-object counter made the
        # rebuilt server "busy" forever (the dead-pool-after-edit bug); a
        # shared one is correct across rebuilds by construction.
        self._inflight: int = 0

    def set_online(self, ok: Optional[bool]) -> None:
        with self._lock:
            self._online = ok

    @property
    def online(self) -> Optional[bool]:
        with self._lock:
            return self._online

    def ban(self, seconds: float, reason: str = "", kind: str = "") -> None:
        with self._lock:
            self.banned_until = max(self.banned_until, time.time() + seconds)
            if reason:
                self.last_error = reason
            if kind:
                self.ban_kind = kind

    def unban(self) -> None:
        with self._lock:
            self.banned_until = 0.0
            self.ban_kind = None

    @property
    def banned(self) -> bool:
        return self.banned_until > time.time()

    def acquire(self, capacity: int) -> bool:
        with self._lock:
            if self.banned_until > time.time() or self._inflight >= capacity:
                return False
            self._inflight += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._inflight = max(0, self._inflight - 1)

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight


_HEALTH: Dict[str, ServerHealth] = {}
_HEALTH_LOCK = threading.Lock()
# sid -> zero-arg callable returning a ProbeResult (ok, kind, detail) — see
# Server._probe.  The background re-probe loop calls these for servers
# marked offline OR banned.
_PROBES: Dict[str, Callable[[], tuple]] = {}


def health_for(sid: str) -> ServerHealth:
    with _HEALTH_LOCK:
        h = _HEALTH.get(sid)
        if h is None:
            h = _HEALTH[sid] = ServerHealth()
        return h


def register_probe(sid: str, probe: Callable[[], bool]) -> None:
    with _HEALTH_LOCK:
        _PROBES[sid] = probe


def reset_health_registry() -> None:
    """Drop every shared health record + probe (test isolation: the
    registry is process-wide, so a ban learned in one test must not
    leak into the next test's same-named server)."""
    with _HEALTH_LOCK:
        _HEALTH.clear()
        _PROBES.clear()


_REPROBE_THREAD: Optional[threading.Thread] = None
_REPROBE_LOCK = threading.Lock()


def _apply_probe(sid: str, res: tuple) -> None:
    """Fold one probe result into the shared health record.

    A probe that answers 200 has verified BOTH facts a ban can rest on:
    the endpoint is reachable AND (for keyed endpoints) the key is
    accepted — so it lifts any ban, whatever it was banned for.  A probe
    that answers 401/403 proves the box is UP and the key is wrong: that
    is an auth ban with its own message, never "offline".  Anything else
    keeps the server out of routing with a reason the GUI can show."""
    ok, kind, detail = res
    h = health_for(sid)
    if ok:
        was_banned = h.banned
        was_offline = h.online is False
        h.set_online(True)
        h.unban()
        if was_banned:
            print(f"[KAISEN] LLM server {sid!r} healthy again — ban lifted")
        elif was_offline:
            print(f"[KAISEN] LLM server {sid!r} back online (re-probe)")
        return
    if kind == "auth":
        h.set_online(True)          # it ANSWERS — the key is wrong, not the box
        h.ban(300, detail or "invalid API key", "auth")
    elif kind == "http":
        h.set_online(True)          # up, but the request is rejected
        h.ban(60, detail or "endpoint error", "http")
    else:                           # down / timeout: unreachable
        h.set_online(False)


def _reprobe_cycle() -> None:
    """One pass: re-probe every known server marked offline OR banned.

    llama.cpp instances die (OOM, box reboot, user restarts them) and come
    back.  Without this loop a single failed request would keep the endpoint
    out of routing for the lifetime of the daemon — the operator sees it
    "offline" in the GUI while it has actually been fine for an hour.
    Banned servers are probed too: a ban is a guess about the past, the
    probe is the fact about NOW, and the fact wins (the old loop skipped
    banned-but-"online" servers, so a ban could never be lifted early)."""
    with _HEALTH_LOCK:
        items = list(_PROBES.items())
    for sid, probe in items:
        h = health_for(sid)
        if h.online is not False and not h.banned:
            continue
        try:
            res = probe()
            if not (isinstance(res, tuple) and len(res) == 3):   # legacy bool
                res = (bool(res), "ok" if res else "down", "")
        except Exception:
            res = (False, "down", "probe raised")
        _apply_probe(sid, res)


def start_reprobe_loop() -> None:
    """Idempotent: at most one daemon thread per process.  The interval comes
    from llm.reprobe_interval (seconds; 0 disables) and is re-read every
    cycle, so it can be tuned live."""
    global _REPROBE_THREAD
    with _REPROBE_LOCK:
        if _REPROBE_THREAD is not None and _REPROBE_THREAD.is_alive():
            return

        def run() -> None:
            while True:
                try:
                    interval = float(get_config().llm.get("reprobe_interval", 30) or 30)
                except Exception:
                    interval = 30.0
                if interval <= 0:
                    time.sleep(60.0)
                    continue
                deadline = time.time() + interval
                while time.time() < deadline:
                    time.sleep(min(5.0, max(0.1, deadline - time.time())))
                try:
                    _reprobe_cycle()
                except Exception:
                    pass  # the loop must never die

        _REPROBE_THREAD = threading.Thread(target=run, name="kaisen-reprobe", daemon=True)
        _REPROBE_THREAD.start()


class ServerError(Exception):
    """Failed LLM call.  `kind` classifies the failure so callers can react
    sensibly instead of treating every error as "server is down":

      - "connection" : endpoint unreachable (refused/DNS) — it is down
      - "stream"     : connection died mid-response — process likely crashed
      - "auth"       : 401/403 — the server IS up, our key is wrong
      - "timeout"    : silence exceeded the (adaptive) deadline
      - "http"       : other HTTP error (5xx etc.) — server up, response bad
      - "unknown"    : anything else
    """

    def __init__(self, message: str, kind: str = "unknown") -> None:
        super().__init__(message)
        self.kind = kind


class GenerationCancelled(Exception):
    """Raised when an in-flight generation is cancelled (engine stop)."""


def _classify(e: Exception) -> str:
    """Map a transport/HTTP exception to a ServerError kind (see class doc).
    Mid-stream breaks are ALSO requests ConnectionErrors — the caller marks
    those "stream" via _wrap, so plain ConnectionError here means the
    connection never carried our response."""
    if isinstance(e, requests.exceptions.HTTPError):
        code = getattr(getattr(e, "response", None), "status_code", 0) or 0
        if code in (401, 403):
            return "auth"
        return "http"
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return "connection"
    if isinstance(e, requests.exceptions.ReadTimeout):
        return "timeout"
    if isinstance(e, (requests.exceptions.ConnectionError, ConnectionError, OSError)):
        return "connection"
    return "unknown"


# One line per failure mode, so the GUI/operator sees WHAT is wrong, not a
# wall of urllib text: "invalid API key" is fixed in the row editor,
# "unreachable" means start the server, "rejected" means the URL/model.
_KIND_HINT = {
    "auth": "invalid API key (the server answered 401/403)",
    "connection": "unreachable (connection refused — is the server running?)",
    "timeout": "timed out (no answer in time)",
    "stream": "stream died mid-response (the process likely crashed)",
    "http": "the server rejected the request (check URL/model)",
}


def _wrap_error(e: Exception, sid: str, mid_stream: bool = False) -> ServerError:
    """Turn a raw exception into a classified ServerError.  A connection-level
    break AFTER bytes were flowing means the server process died mid-response
    (kind "stream") — that is what the dashboard/operator must see, not a
    generic error.  The message leads with the human hint for the kind; the
    raw transport text follows, truncated."""
    if isinstance(e, ServerError):
        return e
    kind = _classify(e)
    if mid_stream and kind == "connection":
        kind = "stream"
    raw = str(e).strip().replace("\n", " ")
    if len(raw) > 160:
        raw = raw[:157] + "..."
    hint = _KIND_HINT.get(kind, "request failed")
    return ServerError(f"{sid}: {hint} — {raw}", kind=kind)

class Server:
    """A configured LLM endpoint with live state."""

    def __init__(self, cfg: Dict[str, Any], global_cfg: FrameworkConfig):
        self._global_cfg = global_cfg
        self.id: str = cfg.get("id", "")
        # User-facing display label.  Free-form, deliberately NOT unique —
        # the user may name several endpoints the same ("GIPPO" x2) and
        # tell them apart by chat slot numbers.
        self.label: str = cfg.get("label", "") or ""
        self.type: str = cfg.get("type", "llama")
        self.url: str = cfg.get("url", "")
        self.base_url: str = cfg.get("base_url", "")
        # OpenAI endpoints are built as base_url + "/chat/completions", but GUI/API edits
        # routinely store the FULL endpoint in base_url (and leave url empty) - that produced
        # ".../chat/completions/chat/completions" 404s and banned a perfectly good server.
        # Normalize both fields to the same canonical base.
        if self.type == "openai":
            for _fld in ("base_url", "url"):
                v = getattr(self, _fld)
                if v.endswith("/chat/completions"):
                    setattr(self, _fld, v[: -len("/chat/completions")])
            if not self.base_url and self.url:
                self.base_url = self.url
        self.model: str = cfg.get("model", "")
        # Client-side chat template for raw /completion servers.  "auto"
        # (default) infers from the model name; "none" disables templating.
        # "auto" is RESOLVED here to a concrete template — leaving it as the
        # literal "auto" would silently fall back to ChatML in
        # _chat_transcript and disable the gpt-oss native framing below.
        raw_tpl = cfg.get("chat_template")
        if raw_tpl in CHAT_TEMPLATES and raw_tpl != "auto":
            self.chat_template: str = raw_tpl
        elif raw_tpl in (None, "", "auto"):
            self.chat_template = _infer_chat_template(self.model)
        else:
            self.chat_template = "auto"
        # Secrets are env-first (KAISEN_SERVER_<ID>_API_KEY / KAISEN_OPENAI_API_KEY);
        # a value in config.json is only a fallback and is never shown in the GUI.
        self.api_key: str = global_cfg.server_api_key(self.id, cfg.get("api_key", ""))
        self.params: Dict[str, Any] = dict(cfg.get("params", {}) or {})
        self.payload_template: str = cfg.get("payload_template", "")
        self.max_concurrent: int = int(cfg.get("max_concurrent", 1))
        self.timeout: float = float(cfg.get("timeout", global_cfg.llm.get("read_timeout", 1200)))
        self.connect_timeout: float = float(cfg.get("connect_timeout", global_cfg.llm.get("connect_timeout", 15)))
        self.nodata_timeout: float = float(cfg.get("nodata_timeout", global_cfg.llm.get("nodata_timeout", 120)))
        # Max silence BEFORE the first token (s).  0 = NO LIMIT (default):
        # wait as long as the server needs to prefill — a slow box must not
        # lose generations.  Set >0 to hard-fail when no token arrives in
        # that many seconds.
        self.first_token_timeout: float = float(
            cfg.get("first_token_timeout", global_cfg.llm.get("first_token_timeout", 0)))
        self.spawn_cmd: List[str] = list(cfg.get("spawn_cmd", []) or [])
        # Local vs remote.  A LOCAL endpoint is one we may probe freely
        # (GET /slots, /props, /health — no tokens); remote endpoints are
        # only ever talked to for real work.  Defaults from the type
        # (llama.cpp = local, openai/remote = remote); an explicit
        # "local": true/false in the spec wins.
        self.local: bool = bool(cfg.get("local", self.type == "llama"))
        self.enabled: bool = bool(cfg.get("enabled", True))
        # Routing profile: the orchestrator prefers the lowest tier that
        # can do the job, then the highest priority, then free capacity.
        self.tier: str = str(cfg.get("tier") or "small").lower()
        self.priority: int = int(cfg.get("priority", 1) or 1)
        self.context_window: int = int(cfg.get("context_window", 0) or 0)
        # Smartness score (0-10) and $ per 1M tokens — routing/cost math.
        # Explicit config wins; absent -> tier default. Local servers = $0.
        self.smartness: float = float(cfg.get("smartness", 0) or 0) or \
            {"tiny": 2.0, "small": 5.0, "large": 8.0}.get(self.tier, 5.0)
        cost_cfg = cfg.get("cost") if isinstance(cfg.get("cost"), dict) else {}
        self.cost_in: float = float(cfg.get("cost_in", cost_cfg.get("in", 0.0)) or 0.0)
        self.cost_out: float = float(cfg.get("cost_out", cost_cfg.get("out", 0.0)) or 0.0)
        self._lock = threading.Lock()
        # Reachability, ban AND in-flight slots live in the PROCESS-WIDE
        # health record: every orchestrator (engines, suggest) and every
        # rebuild of this object see one truth per endpoint.
        self._health = health_for(self.id)
        register_probe(self.id, self._probe)
        # Learned prompt-processing speed (tokens/s), from measured
        # time-to-first-token — scales the first-byte deadline on slow boxes.
        self._prefill_tps: float = 0.0
        self._stats = {"requests": 0, "failures": 0, "total_seconds": 0.0,
                       "last_tps": 0.0, "last_ttft": None,
                       "prefill_tps": 0.0, "last_error": None}
        # Per-server usage budget (max_tokens/max_generations/reset window).
        # Optional; when configured and exhausted, the server drops out of
        # routing until the window rolls over — a frontier model cannot
        # silently burn its allowance.
        from .budget import Budget
        self.budget = Budget.from_spec(cfg)
        # The endpoint's reasoning format, learned from a FREE /props call
        # (no tokens).  llama.cpp: "none" = reasoning is INLINE in content,
        # "separate"/"content" = the server emits a reasoning_content field.
        # OpenAI-compatible APIs ALWAYS separate (delta.reasoning_content).
        # This is how we decide whether to strip reasoning from the content
        # return (guessing was the old way) — never pay to discover it.
        self._reasoning_format: Optional[str] = None
        # Consecutive streams that ended WITHOUT a stop token.  A single one
        # is usually our own abort (Stop/Pause mid-generation) or a hiccup,
        # and marking the endpoint offline for it exiled a perfectly healthy
        # box until the 30 s reprobe cycle finished — every pipeline then
        # waited, the live view showed nothing and the pill read 0 tps.
        self._stream_fails = 0
        # Number of llama.cpp slots the server actually has, once known.
        # Config max_concurrent may be HIGHER than the real slot count
        # (a single-slot box configured with max_concurrent: 2/8) — that
        # mismatch queues N generations behind one slot and the chat view
        # looks dead while they wait.  Learned from /slots; None = unknown.
        self._detected_slots: Optional[int] = None

    def _probe_capacity(self) -> Optional[tuple]:
        """(slot_count, n_ctx) from the endpoint itself — GET /slots and
        GET /props, both free (no tokens).  None = cannot tell (offline,
        not llama.cpp, or the endpoints are missing)."""
        if not self.local or self.type != "llama":
            return None
        base = self._base_of(self.url)
        if not base:
            return None
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        slots: Optional[int] = None
        try:
            r = requests.get(base + "/slots", headers=headers, timeout=5.0)
            if r.status_code == 200:
                d = r.json()
                lst = d if isinstance(d, list) else ([d] if isinstance(d, dict) else [])
                if lst:
                    slots = len(lst)
        except Exception:
            pass
        n_ctx: Optional[int] = None
        try:
            r = requests.get(base + "/props", headers=headers, timeout=5.0)
            if r.status_code == 200:
                g = r.json().get("default_generation_settings") or {}
                if isinstance(g.get("n_ctx"), int) and g["n_ctx"] > 0:
                    n_ctx = g["n_ctx"]
        except Exception:
            pass
        return (slots, n_ctx) if (slots or n_ctx) else None

    def _apply_capacity(self, slots: Optional[int], n_ctx: Optional[int]) -> List[str]:
        """Correct this server's concurrency/context against the REAL
        values the process reports, in memory.  Returns the changes made.
        Policy: max_concurrent is only ever CLAMPED DOWN to the real slot
        count (over-subscription is impossible anyway; a deliberate
        under-subscription by the operator is respected); context_window
        is informational and always corrected to the real n_ctx."""
        changes: List[str] = []
        with self._lock:
            if slots and slots < self.max_concurrent:
                changes.append(
                    f"max_concurrent {self.max_concurrent}->{slots} (real slot count)")
                self.max_concurrent = slots
            if n_ctx and n_ctx != self.context_window:
                changes.append(
                    f"context_window {self.context_window}->{n_ctx} (real n_ctx)")
                self.context_window = n_ctx
        return changes

    # -- capacity / health -------------------------------------------------
    @property
    def busy(self) -> bool:
        return self._health.inflight >= self._capacity

    @property
    def inflight(self) -> int:
        return self._health.inflight

    @property
    def _capacity(self) -> int:
        """Effective concurrency: the configured max_concurrent, CAPPED at
        the real slot count once known.  Over-subscribing a single-slot
        server makes every additional generation queue invisibly behind the
        first — the chat view shows nothing while they wait."""
        if self._detected_slots is not None:
            return max(1, min(self.max_concurrent, self._detected_slots))
        return max(1, self.max_concurrent)

    def acquire(self) -> bool:
        if not self.enabled:
            return False
        # Budget cap: an exhausted server must not take another call —
        # routing skips it until its reset window rolls over.
        if self.budget is not None and self.budget.exhausted():
            return False
        # Ban + slot accounting are checked atomically in the shared health
        # record, so a rebuild (update_server) can neither double the real
        # capacity nor strand the in-flight count of running streams.
        return self._health.acquire(self._capacity)

    def release(self) -> None:
        self._health.release()

    def ban(self, seconds: float = 60.0, reason: str = "", kind: str = "") -> None:
        self._health.ban(seconds, reason, kind)
        with self._lock:
            if reason:
                self._stats["last_error"] = reason

    def unban(self) -> None:
        """Forget the ban: a healthy probe or a saved edit resets the slate."""
        self._health.unban()

    @property
    def banned(self) -> bool:
        return self._health.banned

    def mark_online(self, ok: Optional[bool]) -> None:
        if ok:
            # Confirmed working: forget the transient stream failures.
            with self._lock:
                self._stream_fails = 0
        self._health.set_online(ok)

    def note_stream_failure(self, threshold: int = 2) -> bool:
        """Count a stream that ended without a stop token.  Returns True
        once the endpoint has failed `threshold` times in a row — only then
        is it treated as unreachable (one aborted stream is usually our own
        Stop/Pause, not a dead box)."""
        with self._lock:
            self._stream_fails += 1
            return self._stream_fails >= threshold

    @property
    def online(self) -> Optional[bool]:
        return self._health.online

    # -- reachability / liveness ------------------------------------------
    def _probe(self) -> tuple:
        """Cheap reachability AND key check for the re-probe loop / GUI.

        Returns (ok, kind, detail) — see _apply_probe.  Both probe URLs
        carry the configured key, so a 200 proves the key too (llama.cpp
        serves /health unauthenticated unless --api-key is set, in which
        case a wrong key answers 401 exactly like an OpenAI endpoint).
        A full generation probe would burn tokens; this never predicts."""
        try:
            if self.type == "llama":
                base = self._base_of(self.url)
                if not base:
                    return (False, "http", "no valid endpoint URL configured")
                r = requests.get(base + "/health", headers=self._auth_headers(),
                                 timeout=5.0)
                if r.status_code == 200:
                    # Learn the REAL slot count now (not only when a capped
                    # first-token stream polls /slots) so the concurrency
                    # cap engages from the first probe.  Non-fatal: a /slots
                    # miss leaves _detected_slots unknown.
                    self._learn_slots()
                    # Learn the endpoint's CAPABILITIES (free /props — no
                    # tokens).  reasoning_format tells us whether the server
                    # separates the reasoning channel (separate/content) or
                    # inlines it in content (none) — so we stop GUESSING the
                    # delimiters and strip only when reasoning is actually
                    # in the content stream.
                    self._learn_caps()
                    return (True, "ok", "")
                return self._probe_http(r)
            if self.type == "openai":
                if not self.base_url:
                    return (False, "http", "no base_url configured")
                r = requests.get(self.base_url.rstrip("/") + "/models",
                                 headers=self._auth_headers(), timeout=5.0)
                if r.status_code == 200:
                    return (True, "ok", "")
                return self._probe_http(r)
            return (False, "http", f"unknown server type {self.type!r}")
        except requests.exceptions.Timeout:
            return (False, "down", "probe timed out")
        except Exception as e:
            return (False, "down", f"unreachable: {type(e).__name__}")

    @staticmethod
    def _probe_http(r) -> tuple:
        """Classify a non-200 probe answer into (ok, kind, detail)."""
        code = r.status_code
        if code in (401, 403):
            return (False, "auth", f"invalid API key (HTTP {code})")
        if code == 404:
            return (False, "http", "HTTP 404 — wrong endpoint path")
        return (False, "http", f"HTTP {code}")

    def model_check(self, prompt: str = "Reply with the single word: ok",
                    max_tokens: int = 64) -> Dict[str, Any]:
        """Verify the STREAMING path the engine and GUI actually use.

        `check_health` proves the endpoint answers (a non-streaming
        n_predict=8 poke).  That is NOT the path a generation uses — the
        engine calls request_stream() and the GUI shows its first token.
        A server can pass check_health yet never deliver a token to the
        stream (huge prompt -> minutes of prefill behind a single slot,
        wrong template, a thinking model whose whole budget goes to
        reasoning).  This runs the real streaming call and reports what
        the chat view would actually see, so "server works but the GUI is
        empty" is diagnosed immediately instead of looking like a hang.
        Never fails the run — it is a diagnostic, not a gate."""
        res: Dict[str, Any] = {"ok": False}
        t0 = time.time()
        first_token_at: Optional[float] = None

        def on_token(token: str, n: int = 1, reasoning: bool = False) -> None:
            nonlocal first_token_at
            if first_token_at is None:
                first_token_at = time.time()

        try:
            cap = {"n_predict": max_tokens} if self.type == "llama" else {"max_tokens": max_tokens}
            params = dict(self.params)
            params.update(cap)
            text = self.request_stream(prompt, on_token=on_token, templated=False)
            res = {
                "ok": True,
                "reply": text[:120],
                "chars": len(text),
                "empty": not text.strip(),
                "first_token_s": round(first_token_at - t0, 1) if first_token_at else None,
                "total_s": round(time.time() - t0, 1),
                "prefill_tps": self._stats.get("prefill_tps"),
                "ttft_s": self._stats.get("last_ttft"),
                "streaming_path": True,
            }
            self.mark_online(True)
        except Exception as e:
            res["error"] = str(e)[:200]
            self.mark_online(False)
        return res

    @staticmethod
    def _base_of(url: str) -> Optional[str]:
        """scheme://host:port from an endpoint URL (llama.cpp serves /health
        and /slots at the root).  None when the shape is not recognized."""
        try:
            p = urllib.parse.urlsplit(url or "")
            if p.scheme in ("http", "https") and p.netloc:
                return f"{p.scheme}://{p.netloc}"
        except Exception:
            pass
        return None

    def _slots_snapshot(self) -> tuple:
        """(working, counter_total) from a llama.cpp /slots poll.

        `working` = some slot is currently processing (prompt eval OR token
        prediction); `counter_total` = sum of processed-prompt + predicted
        tokens across slots — an increasing value proves the server is making
        real progress, which lets request_stream distinguish "slow prefill /
        queued behind another request" from "server actually hung".
        (None, None) when the endpoint doesn't expose usable /slots."""
        base = self._base_of(self.url)
        if not base:
            return (None, None)
        try:
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            r = requests.get(base + "/slots", headers=headers, timeout=5.0)
            if r.status_code != 200:
                return (None, None)
            slots = r.json()
        except Exception:
            return (None, None)
        if isinstance(slots, dict):
            slots = [slots]
        if not isinstance(slots, list) or not slots:
            return (None, None)
        # Learn the real slot count so concurrency can never over-subscribe
        # a single-slot server (the "looks dead while N generations queue"
        # field bug).  Config max_concurrent is a hint, not the ceiling.
        if self._detected_slots is None:
            self._learn_slots(slots)
        working = False
        total = 0
        for s in slots:
            if not isinstance(s, dict):
                continue
            if s.get("is_processing"):
                working = True
            total += int(s.get("n_prompt_tokens_processed") or 0) + \
                int(s.get("n_tokens_predicted") or 0)
        return (working, total)

    def _learn_caps(self) -> None:
        """Learn the endpoint's capabilities from a FREE /props call — no
        tokens.  For llama.cpp this reports `reasoning_format` (none =
        reasoning inline in content; separate/content = a reasoning_content
        field) and whether a chat template exists.  Unknown/absent stays
        None; the caller falls back to heuristic stripping only when the
        server truly inlines reasoning."""
        try:
            base = self._base_of(self.url)
            if not base or self.type != "llama":
                return
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            r = requests.get(base + "/props", headers=headers, timeout=5.0)
            if r.status_code != 200:
                return
            d = r.json()
            params = (d.get("default_generation_settings") or {}).get("params") or {}
            fmt = str(params.get("reasoning_format") or "").lower()
            if fmt:
                with self._lock:
                    self._reasoning_format = fmt
            # The real context the box runs with — config context_window
            # drifts (manual entry).  Correct it wherever /props is fetched
            # (health probes, late-coming servers); the boot sweep persists.
            n_ctx = (d.get("default_generation_settings") or {}).get("n_ctx")
            if isinstance(n_ctx, int) and n_ctx > 0 and n_ctx != self.context_window:
                print(f"[KAISEN][capability] {self.id}: "
                      f"context_window {self.context_window}->{n_ctx} (real n_ctx)")
                with self._lock:
                    self.context_window = n_ctx
        except Exception:
            pass

    def _reasoning_separated(self) -> bool:
        """True when the server (or API) delivers reasoning in a SEPARATE
        channel, so content is already the final answer.  OpenAI-compatible
        always does; llama.cpp only when reasoning_format is separate/content
        (not "none")."""
        if self.type == "openai":
            return True
        return self._reasoning_format in ("separate", "content")

    def _learn_slots(self, slots: Optional[List[Any]] = None,
                     force: bool = False) -> Optional[int]:
        """Record the endpoint's REAL slot count.  Config max_concurrent is
        a hint; a single-slot box configured with max_concurrent: 8 queues
        every generation after the first invisibly behind one slot.  The
        slot count is discovered from /slots and caps concurrency so the
        pool never over-subscribes.  Non-fatal: on any miss the value stays
        unknown (None = uncapped).  Returns the count learned (None = the
        probe did not answer).  `force=True` re-probes even a KNOWN count:
        an explicit concurrency edit must not be clamped by a stale probe
        taken before the box was restarted with a different -np."""
        if self._detected_slots is not None and not force:
            return self._detected_slots
        count: Optional[int] = None
        try:
            if slots is None:
                base = self._base_of(self.url or self.base_url)
                if not base:
                    return None
                headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
                r = requests.get(base + "/slots", headers=headers, timeout=5.0)
                if r.status_code != 200:
                    return None
                slots = r.json()
            if isinstance(slots, dict):
                slots = [slots]
            if isinstance(slots, list) and slots:
                count = len(slots)
        except Exception:
            return None
        if count is not None:
            with self._lock:
                self._detected_slots = count
        return count

    # -- silence deadlines ---------------------------------------------------
    def _first_byte_deadline(self, prompt: str) -> Optional[float]:
        """Allowed silence BEFORE the first token, or None = no limit.

        A llama.cpp server sends nothing while it processes (prefills) the
        prompt — on a slow box that can take many minutes.  Killing such a
        generation client-side is exactly what made generations "not get
        counted" in the field: the model was still chewing the prompt, and
        the whole call died of a timeout guess.  The default (0) therefore
        waits as long as needed — accept the output whenever it arrives.
        An explicit `first_token_timeout > 0` is a HARD cap: no token in
        that many seconds -> ServerError(timeout)."""
        cap = float(self.first_token_timeout or 0.0)
        return cap if cap > 0 else None

    def _learn_prefill(self, prompt: str, ttft: float) -> None:
        """EWMA of prompt-processing speed from measured time-to-first-token."""
        tokens = max(64, len(prompt) // 4)
        if ttft > 0.5:
            tps = tokens / ttft
            self._prefill_tps = tps if self._prefill_tps <= 0.0 \
                else 0.7 * self._prefill_tps + 0.3 * tps
            with self._lock:
                self._stats["prefill_tps"] = round(self._prefill_tps, 1)
    def record(self, ok: bool, seconds: float, tokens: int = 0) -> None:
        with self._lock:
            self._stats["requests"] += 1
            if not ok:
                self._stats["failures"] += 1
            self._stats["total_seconds"] += seconds
            if seconds > 0 and tokens > 0:
                self._stats["last_tps"] = tokens / seconds
        # Budget: count REAL tokens observed on the wire (streaming included)
        # plus one generation per call.  Counting here — not at call sites —
        # means every path (request, request_stream, chat) is measured.
        if self.budget is not None and self.budget.configured and ok and tokens > 0:
            self.budget.record(tokens=tokens, generations=1)

    def estimate(self, tokens_in: int, tokens_out: int = 0) -> Dict[str, Any]:
        """Cost/time estimate for one call: expected tokens, wall seconds
        from the measured tps (fallback 10 tps), and $ from per-Mtoken
        prices (0 = free/local server)."""
        with self._lock:
            tps = self._stats["last_tps"] or 10.0
        seconds = (tokens_in + max(tokens_out, tokens_in // 2)) / tps
        usd = (tokens_in / 1_000_000) * self.cost_in + \
              (max(tokens_out, tokens_in // 2) / 1_000_000) * self.cost_out
        return {
            "server": self.id,
            "tokens_in": tokens_in,
            "tokens_out": max(tokens_out, tokens_in // 2),
            "tps": round(tps, 1),
            "seconds": round(seconds, 1),
            "cost_usd": round(usd, 6),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            stats = dict(self._stats)
            avg = (stats["total_seconds"] / stats["requests"]) if stats["requests"] else None
            return {
                "id": self.id,
                "label": self.label,
                "type": self.type,
                "url": self.url or self.base_url,
                "model": self.model,
                "enabled": self.enabled,
                "busy": self._health.inflight >= self._capacity,
                "online": self.online,
                "inflight": self._health.inflight,
                "max_concurrent": self.max_concurrent,
                "detected_slots": self._detected_slots,
                "budget": self.budget.status() if self.budget else None,
                "banned": self.banned,
                # WHY it is banned, in the operator's words ("invalid API
                # key", "unreachable", ...): the GUI shows this next to the
                # BANNED chip so the fix is obvious without reading logs.
                "ban_reason": (self._health.last_error if self.banned else None),
                "ban_kind": (self._health.ban_kind if self.banned else None),
                "tier": self.tier,
                "priority": self.priority,
                "context_window": self.context_window,
                "smartness": self.smartness,
                "cost_in": self.cost_in,
                "cost_out": self.cost_out,
                "stats": {**stats, "avg_seconds": avg},
            }

    # -- request -----------------------------------------------------------
    def _auth_headers(self) -> Dict[str, str]:
        """JSON headers + the RESOLVED api key (env > secrets > config),
        omitted entirely when no key is configured.  Never a hardcoded
        placeholder — the configured key must reach the endpoint."""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _maybe_wrap_native(self, prompt: str) -> str:
        """Open a raw prompt in THIS server's native chat format.

        Every instruct model is trained on its own framing; a bare prompt
        degrades it and the model may emit nothing at all.  Verified live:
        gpt-oss emits erratic continuations, Qwen3 on a bare prompt
        produces only whitespace — both fix themselves once the native
        template is applied.  `chat_template: "none"` opts out (historical
        raw behavior).  Multi-turn roll-your-own loops (deepwork / project
        agent) pass `templated=True` so their own continuation format is
        preserved."""
        if self.type == "llama" and self.chat_template in CHAT_TEMPLATES \
                and self.chat_template != "none":
            return _chat_transcript([{"role": "user", "content": prompt}], self.chat_template)
        return prompt

    def request(self, prompt: str, extra_params: Optional[Dict[str, Any]] = None,
                templated: bool = False) -> str:
        t0 = time.time()
        try:
            if self.type == "llama":
                payload = dict(DEFAULT_PARAMS)
                payload.update(self.params)
                payload.update(extra_params or {})
                payload["prompt"] = prompt if templated else self._maybe_wrap_native(prompt)
                payload = _cap_predict(payload, self._global_cfg)
                resp = requests.post(
                    self.url, json=payload,
                    headers=self._auth_headers(),
                    timeout=(self.connect_timeout, self.timeout),
                )
                resp.raise_for_status()
                resp.encoding = "utf-8"  # charset-less JSON bodies — decode explicitly
                data = resp.json()
                content = strip_reasoning(data.get("content", "")) if isinstance(data, dict) else ""
                tokens = data.get("tokens_predicted") if isinstance(data, dict) else None
                if tokens is None:
                    tokens = max(1, len(content) // 4)
            elif self.type == "openai":
                messages = [{"role": "user", "content": prompt}]
                payload = {"model": self.model, "messages": messages, "stream": False}
                payload.update(self.params)
                payload.update(extra_params or {})
                resp = requests.post(
                    self.base_url.rstrip("/") + "/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    timeout=(self.connect_timeout, self.timeout),
                )
                resp.raise_for_status()
                resp.encoding = "utf-8"  # charset-less JSON bodies — decode explicitly
                data = resp.json()
                # Same rule as the llama branch and the stream path: an
                # OpenAI-compatible llama.cpp server with no reasoning_format
                # set (the default) delivers a hybrid model's thinking INLINE
                # in content ("<think>…</think>answer"), so strip it here too
                # — agent/lesson calls read this path, and a raw thinking
                # block would be context for them, not an answer.
                content = strip_reasoning(data["choices"][0]["message"]["content"] or "")
                try:
                    tokens = int(data.get("usage", {}).get("completion_tokens") or 0) or max(1, len(content) // 4)
                except (KeyError, TypeError):
                    tokens = max(1, len(content) // 4)
            elif self.type == "remote":
                body = self.payload_template.replace("{{PROMPT}}", prompt)
                try:
                    payload = json.loads(body)
                except json.JSONDecodeError:
                    payload = {"prompt": prompt, "text": body}
                resp = requests.post(
                    self.url, json=payload,
                    headers=self._auth_headers(),
                    timeout=(self.connect_timeout, self.timeout),
                )
                resp.raise_for_status()
                resp.encoding = "utf-8"  # charset-less bodies — decode explicitly
                # A custom payload template may still front a hybrid model:
                # strip inline reasoning like every other path (a reply with
                # no marker is returned unchanged).
                content = strip_reasoning(resp.text)
                tokens = max(1, len(content) // 4)
            else:
                raise ServerError(f"unknown server type {self.type!r}")
            self.record(True, time.time() - t0, tokens)
            return content

        except Exception as e:
            self.record(False, time.time() - t0)
            raise _wrap_error(e, self.id) from e

    # -- streaming request ------------------------------------------------
    def _post_stream(self, target: str, headers: Dict[str, str],
                     payload: Dict[str, Any]) -> Any:
        """POST a streaming request.  Transport/HTTP failures become a
        classified ServerError (kind connection/auth/http/timeout) BEFORE
        any bytes flow.  The socket read timeout is only a backstop — the
        real silence policy runs in Python (_consume_stream), so it must
        never fire first: with no first-token cap (the default) the socket
        waits indefinitely; with an explicit cap it outlasts that cap."""
        cap = float(self.first_token_timeout or 0.0)
        if cap > 0:
            sock_read = max(cap, float(self.nodata_timeout), 60.0) + 30.0
        else:
            sock_read = None
        try:
            resp = requests.post(target, json=payload, headers=headers, stream=True,
                                 timeout=(self.connect_timeout, sock_read))
            resp.raise_for_status()
            return resp
        except Exception as e:
            raise _wrap_error(e, self.id) from e

    def request_stream(
        self,
        prompt: str,
        on_token: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        templated: bool = False,
    ) -> str:
        """Stream a completion token-by-token.

        - llama : SSE on /completion (stream: true)
        - openai: SSE on /chat/completions (stream: true)
        - remote: no streaming — plain request, delivered in one chunk

        `cancel_event` is checked between chunks; when set, raises
        GenerationCancelled.  Silence policy: BEFORE the first token the
        allowed silence scales with prompt size and this server's measured
        prefill speed, and is extended (evidence-based) while a llama.cpp
        /slots poll shows visible work — slow prefills and queue waits are
        not failures.  BETWEEN tokens the nodata_timeout applies, so a
        stalled decode still fails fast instead of hanging a producer.
        """
        t0 = time.time()
        if self.type == "remote":
            content = self.request(prompt)
            if on_token:
                on_token(content, max(1, len(content) // 4))
            self.record(True, time.time() - t0, max(1, len(content) // 4))
            return content
        try:
            if self.type == "llama":
                sent = prompt if templated else self._maybe_wrap_native(prompt)
                payload = dict(DEFAULT_PARAMS)
                payload.update(self.params)
                payload.update({"prompt": sent, "stream": True})
                payload = _cap_predict(payload, self._global_cfg)
                target, headers = self.url, self._auth_headers()
            elif self.type == "openai":
                messages = [{"role": "user", "content": prompt}]
                payload = {"model": self.model, "messages": messages, "stream": True}
                payload.update(self.params)
                target = self.base_url.rstrip("/") + "/chat/completions"
                headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
            else:
                raise ServerError(f"{self.id}: unknown server type {self.type!r}")
            resp = self._post_stream(target, headers, payload)
            content, tokens, ttft = self._consume_stream(
                resp, on_token, cancel_event, llama=(self.type == "llama"), prompt=prompt)
            if ttft is not None:
                with self._lock:
                    self._stats["last_ttft"] = round(ttft, 2)
                self._learn_prefill(prompt, ttft)
            self.record(True, time.time() - t0, tokens)
            # Only strip when the endpoint INLINES reasoning in content
            # (llama.cpp reasoning_format=none).  If the server/API already
            # separates it (openai delta.reasoning_content, or llama.cpp
            # reasoning_format=separate/content), content is the final answer
            # as-is — stripping would be guessing at delimiters we were told
            # nothing about.
            return content if self._reasoning_separated() else strip_reasoning(content)
        except GenerationCancelled:
            raise
        except ServerError:
            self.record(False, time.time() - t0)
            raise
        except Exception as e:
            self.record(False, time.time() - t0)
            raise _wrap_error(e, self.id) from e
    def request_chat(self, messages: List[Dict[str, str]],
                     extra_params: Optional[Dict[str, Any]] = None) -> str:
        """Conversational request with proper roles. OpenAI-compatible
        servers get native `messages`; llama/remote get a role-tagged
        transcript so the model continues in assistant role."""
        if self.type == "openai":
            payload = {"model": self.model, "messages": messages, "stream": False}
            payload.update(self.params)
            payload.update(extra_params or {})
            resp = requests.post(
                self.base_url.rstrip("/") + "/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                timeout=(self.connect_timeout, self.timeout),
            )
            resp.raise_for_status()
            resp.encoding = "utf-8"
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        return self.request(_chat_transcript(messages, self.chat_template), extra_params,
                            templated=True)

    def request_chat_stream(self, messages: List[Dict[str, str]],
                            on_token: Optional[Callable[[str], None]] = None,
                            cancel_event: Optional[threading.Event] = None) -> str:
        """Streaming variant of request_chat."""
        if self.type == "openai":
            prompt_txt = " ".join(str(m.get("content", "")) for m in messages)
            payload = {"model": self.model, "messages": messages, "stream": True}
            payload.update(self.params)
            target = self.base_url.rstrip("/") + "/chat/completions"
            headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
            resp = self._post_stream(target, headers, payload)
            content, _, _ = self._consume_stream(resp, on_token, cancel_event, llama=False,
                                                 prompt=prompt_txt)
            return content
        return self.request_stream(_chat_transcript(messages, self.chat_template), on_token=on_token,
                                   cancel_event=cancel_event, templated=True)

    def _consume_stream(
        self,
        resp: Any,
        on_token: Optional[Callable[..., None]],
        cancel_event: Optional[threading.Event],
        llama: bool,
        prompt: str,
    ) -> tuple:
        """Consume a streaming response with a silence policy that never
        kills slow-but-alive servers by default.

        The blocking socket read runs in a worker thread; this method pulls
        lines from a queue and enforces exactly two time policies:
          * BEFORE the first token — nothing at all (default): prefill can
            take as long as it takes; accept the output when it arrives.
            An explicit `first_token_timeout > 0` is a hard cap.
          * BETWEEN tokens — `nodata_timeout`: a stalled decode fails fast.
        Returns (full_text, token_count, time_to_first_token).

        Token counting is REAL: one SSE content event = one token for
        llama.cpp streams and OpenAI-style deltas; the final llama.cpp
        object's `tokens_predicted` (when present) is authoritative.

        Degenerate-stream guard: a reply that collapses into '?????...'
        repeats is rejected here (ServerError) so the orchestrator bans
        the endpoint and retries elsewhere instead of streaming junk.
        """
        q: "queue.Queue" = queue.Queue()

        def worker() -> None:
            try:
                for raw in resp.iter_lines(decode_unicode=False):
                    q.put(("line", raw))
                q.put(("done", None))
            except Exception as e:
                q.put(("error", e))

        threading.Thread(target=worker, name=f"kaisen-llm-{self.id}", daemon=True).start()
        chunks: List[str] = []
        token_count = 0
        final_count: Optional[int] = None
        total_chars = 0
        qmark_chars = 0
        t_start = time.time()
        ttft: Optional[float] = None
        cap = self._first_byte_deadline(prompt)
        first_deadline = (t_start + cap) if cap is not None else None
        last_data = t_start
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise GenerationCancelled("generation cancelled")
                # Wake at most every 2 s so a cancel is honored promptly.
                remaining = 2.0 if ttft is None \
                    else max(0.2, min(float(self.nodata_timeout), 2.0))
                try:
                    tag, item = q.get(timeout=remaining)
                except queue.Empty:
                    now = time.time()
                    if ttft is None:
                        if first_deadline is None or now < first_deadline:
                            continue  # no cap (default), or inside the cap — keep waiting
                        # Explicit cap reached with no token yet.  A /slots
                        # poll only colors the diagnostic — the cap is hard.
                        working, _total = self._slots_snapshot() if llama else (None, None)
                        raise ServerError(
                            f"{self.id}: no tokens after {now - t_start:.0f}s of silence "
                            f"(first-token timeout {first_deadline - t_start:.0f}s)"
                            + (" — server shows no visible work (may be hung)"
                               if working is False else ""),
                            kind="timeout")
                    if now - last_data < float(self.nodata_timeout):
                        continue  # poll woke early — silence still within bounds
                    raise ServerError(
                        f"{self.id}: no data for {now - last_data:.0f}s between tokens "
                        f"(nodata timeout {float(self.nodata_timeout):.0f}s)", kind="timeout")
                if tag == "error":
                    raise _wrap_error(item, self.id, mid_stream=True) from item
                if tag == "done":
                    break
                raw = item
                now = time.time()
                last_data = now
                if ttft is None:
                    ttft = now - t_start
                # llama.cpp sends `text/event-stream` with no charset;
                # requests then guesses ISO-8859-1 and mangles every
                # non-ASCII token (mojibake like "commandâ\x80\x91line").
                # SSE payloads are UTF-8 by spec — decode explicitly.
                line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
                line = line.strip()
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("error"):
                        raise ServerError(f"{self.id}: server error: {obj['error']}", kind="http")
                    if llama:
                        token = obj.get("content", "")
                        if isinstance(obj.get("tokens_predicted"), int):
                            final_count = obj["tokens_predicted"]
                        if obj.get("stop"):
                            if token:
                                chunks.append(token)
                                token_count += 1
                                total_chars += len(token)
                                qmark_chars += token.count("?")
                                if on_token:
                                    on_token(token, 1)
                            break
                    else:
                        # OpenAI-compatible: the API ALREADY separates the
                        # reasoning channel — `delta.reasoning_content` (the
                        # model's thinking) vs `delta.content` (the final
                        # answer).  Never guess delimiters here: forward the
                        # reasoning tokens to the LIVE VIEW / raw capture so
                        # they are not lost, but keep them OUT of the returned
                        # content (which is what extract_code consumes).
                        try:
                            rt = obj["choices"][0]["delta"].get("reasoning_content", "")
                        except (KeyError, IndexError, TypeError):
                            rt = ""
                        if rt and on_token:
                            # reasoning stays out of the returned content —
                            # it is only surfaced live / captured as raw, and
                            # flagged so the live view renders it gray.
                            on_token(rt, 1, True)
                        try:
                            token = obj["choices"][0]["delta"].get("content", "")
                        except (KeyError, IndexError, TypeError):
                            token = ""
                        if token is None:
                            token = ""
                        if not token:
                            continue
                    if token:
                        chunks.append(token)
                        token_count += 1
                        total_chars += len(token)
                        qmark_chars += token.count("?")
                        if total_chars > 200 and qmark_chars / total_chars > 0.9:
                            raise ServerError(
                                f"{self.id}: degenerate stream "
                                f"({qmark_chars}/{total_chars} '?' chars) — rejecting",
                                kind="unknown")
                        if on_token:
                            on_token(token, 1)
                else:
                    # Non-SSE JSON body: a plain (non-streaming) reply from a
                    # server that ignored stream:true.  Parse it once.
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if llama:
                        token = obj.get("content", "")
                        if isinstance(obj.get("tokens_predicted"), int):
                            final_count = obj["tokens_predicted"]
                    else:
                        try:
                            token = obj["choices"][0]["message"]["content"]
                        except (KeyError, IndexError, TypeError):
                            token = ""
                    if token:
                        chunks.append(token)
                        token_count += 1
                        if on_token:
                            on_token(token, 1)
                    break
            return "".join(chunks), (final_count if final_count is not None else token_count), ttft
        finally:
            try:
                resp.close()
            except Exception:
                pass


class ModelOrchestrator:
    """Round-robin pool over active servers with retries and banning."""

    def __init__(self, config: FrameworkConfig | None = None):
        self.cfg = config or get_config()
        self._lock = threading.Lock()
        self._servers: Dict[str, Server] = {}
        self._active_ids: List[str] = []
        self._rr = 0
        # PARALLEL GENERATIONS share the pool: parallel_gens caps how many
        # LLM slots a project may hold at once, not a queue of generations.
        # A slot is granted for ONE generation and released when the stream
        # ends, so no project can park on an endpoint: `_last` maps
        # "engine|pipeline" -> the endpoint that pipeline last streamed on
        # (cache affinity + telemetry), and it is NOT a quota.  A pipeline
        # waiting for a slot holds no prompt/session/generation.
        self._last: dict[str, str] = {}
        # OPT-IN reservation (project spec `engine.reserve: true`): a
        # reserving project HOLDS its endpoint across generations so its
        # pipelines always have a server — `_hold` maps "engine|pipeline" ->
        # the endpoint held for it, and those endpoint slots are off-limits
        # to everyone else until the engine stops/pauses/shrinks.
        self._hold: dict[str, str] = {}
        # Generations currently in flight per engine — the number the
        # OPTIONAL per-project cap (`engine.max_parallel`) is checked
        # against.  No cap = the project may use every free slot.
        self._live: dict[str, int] = {}
        # Fair round-robin between PROJECTS (one generation per turn):
        # `_need_order` lists the engines that have a pipeline waiting for a
        # slot, in service order, and `_need` counts those pipelines.  Only
        # the head may take a free slot, and every attempt sends it to the
        # back, so ten projects on six endpoints rotate their generations
        # instead of the first project taking the pool.
        self._need: dict[str, int] = {}
        self._need_order: list[str] = []
        # Running engines + auto-generation flag.  AUTO projects
        # (`engine.parallel_gens: 0`) have no fixed cap: their fair share is
        # recomputed from the number of running projects so 8 projects on 13
        # slots take 2/2/.../1 instead of the first project grabbing all 13.
        self._engine_auto: dict[str, bool] = {}
        # POOL-WIDE parallel generation target (the dashboard PARALLEL GENS
        # chip): maximum ACTIVE generations across ALL projects.  None means
        # "use every configured server slot".  Lowering this never cancels
        # in-flight generations: new grants pause while active > target,
        # then resume at the target with the normal fair level-fill.
        self._pool_parallel_gens: Optional[int] = None
        # When an auto engine registered / last had a pipeline waiting.
        # A freshly restored engine counts for the first few seconds even
        # before its producers ask for a slot (startup fairness), then an
        # engine that is busy on shared worker candidates stops holding
        # an empty share for the others.
        self._engine_registered_at: dict[str, float] = {}
        self._engine_last_wait_at: dict[str, float] = {}
        # Rate limit for on-demand reprobing (see _kick_reprobe).  Its OWN
        # lock: the caller already holds `_lock`, which is not reentrant.
        self._kick_lock = threading.Lock()
        self._last_kick = 0.0
        # POOL LAYOUT (cached): the active endpoints grouped into priority
        # brackets — (tier rank, -priority) in service order, best first —
        # each carrying its own rotation cursor, plus how many slots per
        # endpoint are RESERVED (opt-in `engine.reserve`).  Rebuilt when the
        # server set or the active list changes, so a pick walks a bracket
        # from its cursor (O(1) when a slot is free) instead of sorting the
        # whole pool on every call: hundreds of endpoints stay flat-cost.
        self._layout: list[dict[str, Any]] = []
        self._layout_of: dict[str, int] = {}
        self._layout_src: tuple = ()
        self._held_count: dict[str, int] = {}
        # Waiters park here while every slot is busy: a FIFO queue like the
        # worker pool's, woken the moment a slot frees (release() notifies)
        # instead of every pipeline polling on its own 1s timer.
        self._free_slot = threading.Condition()
        self._status: Dict[str, Any] = {"state": "idle", "last_activity": None}
        # Per-(server, skill) scoreboard: attempts / one-shot successes /
        # wins / accumulated $ — the data behind "which model does what
        # best, and what is better to just not use". Persisted NEXT TO the
        # config (sibling file, gitignored) — never inside config.json.
        self._stats_path = Path(str(self.cfg.path) + ".skill_stats.json") \
            if getattr(self.cfg, "path", None) else (FRAMEWORK_ROOT / "model_stats.json")
        self._skill_stats: Dict[tuple, Dict[str, Any]] = {}
        self._load_stats()
        self._reload_servers()
        start_reprobe_loop()
        # Boot-time capability check: the registry's max_concurrent /
        # context_window are manual entries that drift from what the local
        # boxes actually run with.  Probe every LOCAL server (GET /slots +
        # GET /props — free, no tokens, never touches remote endpoints)
        # and correct + persist the drift.  Background: a dead box must
        # not delay startup.
        threading.Thread(target=self._startup_capability_check, daemon=True).start()

    def _startup_capability_check(self) -> None:
        """One-shot boot sweep over LOCAL servers: compare the configured
        concurrency/context with the real values and correct them.  Local
        only — a remote endpoint is never probed."""
        any_change = False
        for sid, s in list(self._servers.items()):
            if not s.local:
                continue
            try:
                real = s._probe_capacity()
            except Exception:
                continue
            if real is None:
                continue  # offline / not a llama.cpp shape — leave as-is
            slots, n_ctx = real
            changes = s._apply_capacity(slots, n_ctx)
            if changes:
                print(f"[KAISEN][capability] {sid}: {'; '.join(changes)} — corrected")
                any_change = True
        if any_change:
            self.persist()

    # -- skill scoreboard --------------------------------------------------
    def _load_stats(self) -> None:
        data = load_json(self._stats_path, None)
        if isinstance(data, dict):
            self._skill_stats = {
                tuple(k.split("\x1f")): dict(v)
                for k, v in data.items()
                if isinstance(v, dict)
            }

    def _save_stats(self) -> None:
        try:
            save_json(self._stats_path, {
                "\x1f".join(k): v for k, v in self._skill_stats.items()
            })
        except Exception:  # stats must never break a generation
            pass

    def record_call(self, server_id: str, skill: str, cost_usd: float = 0.0) -> None:
        """Every completed LLM call for a skill: attempts + accumulated $."""
        with self._lock:
            st = self._skill_stats.setdefault(
                (server_id, skill),
                {"attempts": 0, "oneshots": 0, "wins": 0, "cost_usd": 0.0})
            st["attempts"] += 1
            st["cost_usd"] = round(st["cost_usd"] + cost_usd, 6)
            self._save_stats()

    def record_outcome(self, server_id: str, skill: str, kind: str) -> None:
        """Skill outcome: 'oneshot' (first-try success, no corrective
        loop) or 'win' (the skill's end goal achieved)."""
        if kind not in ("oneshot", "win"):
            return
        with self._lock:
            st = self._skill_stats.setdefault(
                (server_id, skill),
                {"attempts": 0, "oneshots": 0, "wins": 0, "cost_usd": 0.0})
            st[kind + "s"] += 1
            self._save_stats()

    def model_stats(self) -> List[Dict[str, Any]]:
        """The scoreboard: one row per (server, skill)."""
        with self._lock:
            out = []
            for (sid, skill), st in sorted(self._skill_stats.items()):
                s = self._servers.get(sid)
                attempts = int(st.get("attempts", 0))
                oneshots = int(st.get("oneshots", 0))
                wins = int(st.get("wins", 0))
                out.append({
                    "server_id": sid,
                    "label": s.label if s else sid,
                    "tier": s.tier if s else "?",
                    "skill": skill,
                    "attempts": attempts,
                    "oneshots": oneshots,
                    "wins": wins,
                    "oneshot_rate": round(oneshots / attempts, 3) if attempts else None,
                    "win_rate": round(wins / attempts, 3) if attempts else None,
                    "cost_usd": round(float(st.get("cost_usd", 0.0)), 6),
                })
            return out

    def allowlist_for(self, skill: str) -> List[str]:
        """Per-skill model allowlist from config: entries are server ids
        or 'tier:<tier>'. Empty/absent = no restriction."""
        return list((self.cfg.llm.get("allowlists") or {}).get(skill, []) or [])

    def _allowed(self, sid: str, skill: Optional[str]) -> bool:
        if not skill:
            return True
        rules = self.allowlist_for(skill)
        if not rules:
            return True
        s = self._servers.get(sid)
        if s is None:
            return False
        for r in rules:
            r = str(r).strip()
            if r.startswith("tier:"):
                if s.tier == r[5:].strip().lower():
                    return True
            elif r == sid:
                return True
        return False

    def _skill_quality(self, sid: str, skill: str) -> float:
        """Smoothed quality 0..1 for adaptive routing: one-shots count
        1, wins count 3 (a champion proves more than a pass)."""
        st = self._skill_stats.get((sid, skill), {})
        attempts = int(st.get("attempts", 0))
        oneshots = int(st.get("oneshots", 0))
        wins = int(st.get("wins", 0))
        return (oneshots + 3.0 * wins) / (attempts + 2.0)

    def _skill_cost(self, sid: str) -> float:
        s = self._servers.get(sid)
        if s is None:
            return 0.0
        est = s.estimate(1024, 512)
        return float(est.get("cost_usd", 0.0) or 0.0)


    # -- registry management ----------------------------------------------
    def _rebuild_layout(self) -> None:
        """Group the ACTIVE endpoints into priority brackets, best bracket
        first, each with its own rotation cursor.  Called with `self._lock`
        held (config/active-list changes)."""
        buckets: Dict[tuple, List[str]] = {}
        for sid in self._active_ids:
            srv = self._servers.get(sid)
            if srv is None:
                continue
            buckets.setdefault((TIER_RANK.get(srv.tier, 1),
                                -int(srv.priority or 1)), []).append(sid)
        self._layout = [
            {"tier": k[0], "prio": -k[1], "sids": buckets[k], "cursor": 0,
             "pos": {sid: i for i, sid in enumerate(buckets[k])}}
            for k in sorted(buckets)
        ]
        self._layout_of = {sid: i for i, br in enumerate(self._layout)
                           for sid in br["sids"]}
        self._layout_src = (id(self._servers), id(self._active_ids))

    def _ensure_layout(self) -> None:
        """Rebuild the cached pool layout when the server registry or the
        active list was REPLACED (every mutating path also rebuilds
        eagerly — this is the safety net for direct assignment).  Called
        with `self._lock` held."""
        if self._layout_src != (id(self._servers), id(self._active_ids)):
            self._rebuild_layout()

    def register_engine(self, engine_key: str, auto: bool = False) -> None:
        """Record a running engine for fair auto-generation sharing."""
        with self._lock:
            key = str(engine_key)
            self._engine_auto[key] = bool(auto)
            self._engine_registered_at[key] = time.monotonic()
            self._engine_last_wait_at.setdefault(key, 0.0)
        with self._free_slot:
            self._free_slot.notify_all()

    def set_pool_parallel_gens(self, n: Optional[int]) -> Optional[int]:
        """Set the POOL-WIDE active-generation target (None/<=0 = no extra
        target; use configured server capacity).  Lowering it is graceful:
        existing generations keep streaming; `_pick_server` refuses new
        grants while total live generations >= target, then resumes fair
        level-fill below target."""
        with self._lock:
            if n is None:
                self._pool_parallel_gens = None
            else:
                try:
                    v = int(n)
                except (TypeError, ValueError):
                    v = 0
                self._pool_parallel_gens = max(1, v) if v > 0 else None
            cap = self._pool_parallel_gens
        with self._free_slot:
            self._free_slot.notify_all()
        return cap

    def pool_parallel_gens(self) -> Optional[int]:
        """Current pool-wide active-generation target, or None."""
        with self._lock:
            return self._pool_parallel_gens

    def unregister_engine(self, engine_key: str) -> None:
        """An engine stopped/paused: remove it from the fair-share roster."""
        with self._lock:
            key = str(engine_key)
            self._engine_auto.pop(key, None)
            self._engine_registered_at.pop(key, None)
            self._engine_last_wait_at.pop(key, None)
        with self._free_slot:
            self._free_slot.notify_all()

    def configured_parallel_capacity(self) -> int:
        """Total configured slots across active, enabled servers.

        Used for `engine.parallel_gens: 0` ("auto"): each project gets
        enough producer pipelines to take every available slot, while the
        fair service queue below distributes those slots evenly across all
        running projects (fewer projects => each takes more slots; more
        projects than slots => round-robin time-share)."""
        with self._lock:
            self._ensure_layout()
            total = 0
            for sid in self._active_ids:
                srv = self._servers.get(sid)
                if srv is None or not srv.enabled:
                    continue
                total += max(1, int(srv.max_concurrent or 1))
            return max(1, total)

    def _reload_servers(self) -> None:
        with self._lock:
            self._servers = {}
            for sc in self.cfg.llm.get("servers", []) or []:
                if sc.get("id"):
                    self._servers[sc["id"]] = Server(sc, self.cfg)
            self._active_ids = [i for i in self.cfg.llm.get("active_ids", []) if i in self._servers]
            if not self._active_ids:
                self._active_ids = [s for s in self._servers if self._servers[s].enabled]
                self.cfg.llm["active_ids"] = list(self._active_ids)
                self.cfg.save()
            self._rebuild_layout()

    def persist(self) -> None:
        with self._lock:
            self.cfg.llm["servers"] = [self._server_spec(s) for s in self._servers]
            self.cfg.llm["active_ids"] = list(self._active_ids)
        self.cfg.save()

    def _server_spec(self, sid: str) -> Dict[str, Any]:
        s = self._servers[sid]
        # api_key is deliberately NOT persisted: secrets come from the
        # environment (KAISEN_SERVER_<ID>_API_KEY) or are re-entered.
        return {
            "id": s.id, "label": s.label, "type": s.type, "url": s.url, "base_url": s.base_url,
            "model": s.model, "params": s.params, "chat_template": s.chat_template,
            "payload_template": s.payload_template, "max_concurrent": s.max_concurrent,
            "timeout": s.timeout, "enabled": s.enabled,
            "local": s.local, "spawn_cmd": s.spawn_cmd,
            "budget": getattr(s, "budget", None) and s.budget.config or None,
            "tier": s.tier, "priority": s.priority, "context_window": s.context_window,
            "smartness": s.smartness, "cost_in": s.cost_in, "cost_out": s.cost_out,
        }

    def list_servers(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [self._servers[s].snapshot() for s in sorted(self._servers)]

    def add_server(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        sid = spec.get("id")
        if not sid:
            raise ValueError("server id required")
        with self._lock:
            self._servers[sid] = Server(spec, self.cfg)
            if spec.get("enabled", True):
                if sid not in self._active_ids:
                    self._active_ids.append(sid)
            self._rebuild_layout()
            # Learn real capabilities (slot count, reasoning_format) so the
            # concurrency cap is correct from the first call.  Background —
            # a slow endpoint must not block server add.
            threading.Thread(target=self._learn_server_caps, args=(sid,),
                             daemon=True).start()
        self.persist()
        return self._servers[sid].snapshot()

    # Fields an /api/servers/update may change.  id is immutable (it keys
    # secrets, health and budgets); enabled/active live in the checkbox;
    # budget has its own modal; params/templates are spec-level, not row
    # fields.
    EDITABLE_FIELDS = ("label", "type", "url", "base_url", "model",
                       "max_concurrent", "timeout", "tier", "priority",
                       "context_window", "local")

    def update_server(self, sid: str, patch: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a partial patch to one server: merge into its stored spec
        and rebuild the Server in place (same id, same active membership).
        api_key is NOT handled here — the caller saves the secret first so
        the rebuilt Server resolves the new key by id.  An edit that touches
        max_concurrent re-probes the REAL slot count synchronously and
        returns any clamp it had to apply in `changes` (the GUI toasts it)
        — silently snapping the number back read as "editing concurrency
        fails"."""
        with self._lock:
            if sid not in self._servers:
                raise KeyError(sid)
            old = self._servers[sid]
            merged = self._server_spec(sid)
            for k, v in patch.items():
                if k in self.EDITABLE_FIELDS:
                    merged[k] = v
            # A type change re-decides locality (llama.cpp is probeable,
            # openai/remote is not) unless the patch sets it explicitly.
            if "type" in patch and "local" not in patch:
                merged["local"] = str(patch.get("type", "")).lower() == "llama"
            merged["id"] = sid
            srv = Server(merged, self.cfg)
            # Carry the learned slot count over the rebuild (re-learned in
            # the background right after).  In-flight slots need NO carry:
            # they live in the shared health record, so streams running on
            # the old object release on the same counter this object
            # acquires from — the old per-object carry silently STRANDED
            # the count (streams that had grabbed the old object released
            # there, the new object stayed "busy" forever and every call
            # after an edit died: the dead-pool-after-edit bug).
            srv._detected_slots = old._detected_slots
            changes: List[str] = []
            if "max_concurrent" in patch:
                # The operator just touched the number: the boot-time probe
                # is not allowed to veto it.  Re-probe NOW — if the box
                # answers, its truth wins (clamp down, reported).  If it
                # does not answer and the edit RAISED above the stale cap,
                # the edit wins: drop the stale cap rather than silently
                # reverting the number (the raise-and-nothing-happens bug).
                want = srv.max_concurrent
                if srv._learn_slots(force=True) is None and srv._detected_slots is not None \
                        and want > srv._detected_slots:
                    changes.append(
                        f"max_concurrent {want}: slot re-probe failed, trusting the edit "
                        f"over the stale cap of {srv._detected_slots}")
                    srv._detected_slots = None
                changes.extend(srv._apply_capacity(srv._detected_slots, srv.context_window))
            self._servers[sid] = srv
            # The endpoint just CHANGED: a ban recorded against the old
            # config must not exile the new one.  Forget it and let the
            # first real call (or the background caps probe) re-decide.
            srv.unban()
            srv.mark_online(None)
            self._rebuild_layout()
            threading.Thread(target=self._learn_server_caps, args=(sid,),
                             daemon=True).start()
        self.persist()
        # A raised cap must wake the waiters parked in _acquire_server this
        # second, not on the next safety re-pick tick.
        with self._free_slot:
            self._free_slot.notify_all()
        out = self._servers[sid].snapshot()
        if changes:
            out["changes"] = changes
        return out

    def remove_server(self, sid: str) -> None:
        with self._lock:
            self._servers.pop(sid, None)
            was_active = sid in self._active_ids
            self._active_ids = [i for i in self._active_ids if i != sid]
            self._rebuild_layout()
        if was_active:
            # Removing an endpoint is the strongest deactivate there is.
            self.kill_sessions_on([sid])
        self.persist()

    def _learn_server_caps(self, sid: str) -> None:
        """Eagerly (background) learn a server's REAL capabilities — the
        llama.cpp slot count and reasoning_format — so the concurrency cap
        and reasoning handling are correct from the FIRST call.  A 1-slot
        server configured with max_concurrent=2 would otherwise accept 2
        concurrent requests and queue the 2nd invisibly behind the 1st (the
        'prefill forever / looks dead' symptom), until a health check
        happened to run.  Free: GET /slots + /props, no tokens."""
        s = self._servers.get(sid)
        if s is None:
            return
        try:
            s._learn_slots()
            s._learn_caps()
            # Clamp drift right away: a just-added server must never keep
            # a wrong max_concurrent/context_window (context was already
            # corrected by _learn_caps from /props).
            changes = s._apply_capacity(s._detected_slots, s.context_window)
            if changes:
                print(f"[KAISEN][capability] {sid}: {'; '.join(changes)} — corrected")
                self.persist()
        except Exception:
            pass

    def set_active(self, ids: List[str], persist: bool = True, kill: bool = True) -> None:
        with self._lock:
            new_ids = [i for i in ids if i in self._servers]
            removed = [i for i in self._active_ids if i not in new_ids]
            for i in new_ids:
                if i not in self._active_ids:
                    # Newly activated: forget reachability so the GUI
                    # probes exactly once.
                    self._servers[i].mark_online(None)
            self._active_ids = new_ids
            self._rebuild_layout()
            # Eagerly learn capabilities for the newly-activated servers so
            # the concurrency cap engages immediately (see _learn_server_caps).
            for i in new_ids:
                if not self._servers[i]._detected_slots:
                    threading.Thread(target=self._learn_server_caps, args=(i,),
                                     daemon=True).start()
        if removed and kill:
            # DEACTIVATION IS AN ORDER, NOT A SUGGESTION: chats streaming on
            # a removed endpoint are killed now (cancel -> GenerationCancelled
            # -> the producer records the generation cancelled).  Waiting for
            # the stream to finish made "deactivate" indistinguishable from
            # "do nothing" while a 20-minute generation held the slot.
            # `kill=False` is for ROUTING-ONLY changes (the per-project model
            # override narrows the shared pool): the override's owner asked
            # for a different model, it did NOT evict anyone — killing every
            # other project's live chat made "change model" cancel the world.
            self.kill_sessions_on(removed)
        if persist:
            self.persist()

    def kill_sessions_on(self, server_ids: List[str]) -> int:
        """Cancel every live session bound to one of `server_ids`.  The
        orchestrator does not own the SessionHub (engines do), so the server
        layer injects the killer via `session_killer` (set by the dashboard
        at orchestrator creation).  Returns the number of sessions killed."""
        killer = getattr(self, "session_killer", None)
        if not killer or not server_ids:
            return 0
        try:
            return killer(list(server_ids)) or 0
        except Exception:
            return 0

    def set_enabled(self, sid: str, enabled: bool) -> None:
        with self._lock:
            if sid in self._servers:
                self._servers[sid].enabled = enabled
        self.persist()

    def set_label(self, sid: str, label: str) -> Dict[str, Any]:
        """Set a server's display label.  Labels are free-form and NOT
        unique: two endpoints may share a label ("GIPPO" x2); the pill
        tells them apart by the endpoint address and chat slot numbers."""
        with self._lock:
            s = self._servers.get(sid)
            if s is None:
                raise ValueError("unknown server")
            s.label = (label or "").strip()
        self.persist()
        return self._servers[sid].snapshot()

    def check_health(self, sid: str) -> Dict[str, Any]:
        """Probe a server endpoint with a trivial request.

        A pass LIFTS any ban (the endpoint just answered a real call — the
        old code only set `online`, leaving the server BANNED and unroutable
        while the GUI showed "health OK", the 'probe says ok but nothing
        works' bug).  A failure reports the classified kind with a human
        message and bans only what deserves a ban."""
        s = self._servers.get(sid)
        if s is None:
            return {"ok": False, "error": "unknown server"}
        try:
            # Cap the probe HARD (8 tokens): a rambling local model must
            # not turn a connectivity test into a minutes-long essay.
            cap = {"n_predict": 8} if s.type == "llama" else {"max_tokens": 8}
            text = s.request("Reply with the single word: ok", cap)
            s.mark_online(True)
            s.unban()
            # The activation probe runs for fresh (online=None) servers;
            # this is the one reliable hook to learn the REAL slot count so
            # the concurrency cap engages from the very first generation.
            s._learn_slots()
            return {"ok": True, "reply": text[:80], "detected_slots": s._detected_slots}
        except ServerError as e:
            kind = e.kind
            # auth/http: the box ANSWERS — it is not offline, the request
            # or the key is wrong.  Only a transport failure means offline.
            s.mark_online(kind not in ("auth", "http"))
            if kind == "auth":
                s.ban(300, str(e), "auth")
            elif kind in ("http", "timeout"):
                s.ban(60, str(e), kind)
            return {"ok": False, "error": str(e), "kind": kind}
        except Exception as e:
            s.mark_online(False)
            return {"ok": False, "error": f"{sid}: request failed — {e}", "kind": "unknown"}

    def check_model(self, sid: str, prompt: str = "Reply with the single word: ok",
                    max_tokens: int = 64) -> Dict[str, Any]:
        """Verify the STREAMING path (what a generation + the GUI live view
        use).  check_health uses a non-streaming poke; this catches servers
        that answer yet never deliver a token to the stream — the 'generates
        in the model log but the KAISEN chat stays empty' field bug."""
        s = self._servers.get(sid)
        if s is None:
            return {"ok": False, "error": "unknown server"}
        return s.model_check(prompt=prompt, max_tokens=max_tokens)

    # -- use ---------------------------------------------------------------
    @property
    def active_config(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            for sid in self._active_ids:
                s = self._servers.get(sid)
                if s and not s.banned and s.enabled:
                    return s.snapshot()
        return None

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return any(self._servers[s].busy for s in self._active_ids if s in self._servers)

    def ensure_active(self) -> bool:
        """True if at least one usable server exists."""
        return self.active_config is not None

    def request(self, prompt: str, pipeline_id: int = 0, max_retries: Optional[int] = None,
                min_tier: str = "tiny", skill: str = "unknown") -> str:
        """Send a prompt, routed to the lowest tier that can serve it, with
        per-server retries and fallback. Raises ServerError when all fail."""
        retries = max_retries if max_retries is not None else int(self.cfg.llm.get("max_retries", 3))
        backoff = float(self.cfg.llm.get("retry_backoff", 2.0))
        last_err: Optional[str] = None
        self._status.update({"state": "writing", "last_activity": time.time()})
        try:
            for attempt in range(retries):
                sid = self._acquire_server(min_tier=min_tier, skill=skill)
                s = self._servers[sid]
                try:
                    out = s.request(prompt)
                    s.mark_online(True)
                    self._status.update({"state": "idle"})
                    self.record_call(sid, skill, self._call_cost(s, prompt, out))
                    return out
                except ServerError as e:
                    last_err = str(e)
                    if e.kind == "connection":
                        # Endpoint unreachable: it really is offline.
                        s.mark_online(False)
                    elif e.kind == "stream":
                        # Died mid-response: exile only if it keeps happening.
                        if s.note_stream_failure():
                            s.mark_online(False)
                    elif e.kind == "auth":
                        # The server ANSWERED (it is online); our key is wrong.
                        # Longer ban so the pool stops re-hammering it every
                        # cycle with the same bad key.
                        s.ban(seconds=300, reason=last_err, kind="auth")
                    else:
                        # timeout / http / unknown: slow or flaky — never mark
                        # a server offline from that alone (the old behavior
                        # permanently exiled one slow prefill).
                        s.ban(seconds=min(300, 30 * (attempt + 1)), reason=last_err, kind=e.kind)
                    time.sleep(backoff * (attempt + 1))
                finally:
                    s.release()
            raise ServerError(f"all LLM servers failed: {last_err}")
        finally:
            self._status.update({"state": "idle"})
    def request_chat_stream(
        self,
        messages: List[Dict[str, str]],
        max_retries: Optional[int] = None,
        on_token: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        session: Optional[Any] = None,
        min_tier: str = "tiny",
        skill: str = "unknown",
    ) -> tuple:
        """Conversational stream over the pool (see request_stream)."""
        retries = max_retries if max_retries is not None else int(self.cfg.llm.get("max_retries", 3))
        backoff = float(self.cfg.llm.get("retry_backoff", 2.0))
        last_err: Optional[str] = None
        self._status.update({"state": "writing", "last_activity": time.time()})
        try:
            for attempt in range(retries):
                sid = self._acquire_server(cancel_event=cancel_event, session=session,
                                           min_tier=min_tier, skill=skill)
                s = self._servers[sid]
                try:
                    out = s.request_chat_stream(messages, on_token=on_token, cancel_event=cancel_event)
                    self._status.update({"state": "idle"})
                    prompt_txt = " ".join(str(m.get("content", "")) for m in messages)
                    self.record_call(sid, skill, self._call_cost(s, prompt_txt, out))
                    return out, sid
                except GenerationCancelled:
                    raise
                except ServerError as e:
                    last_err = str(e)
                    if e.kind == "connection":
                        s.mark_online(False)
                    elif e.kind == "stream":
                        if s.note_stream_failure():
                            s.mark_online(False)
                    elif e.kind == "auth":
                        s.ban(seconds=300, reason=last_err, kind="auth")
                    else:
                        s.ban(seconds=min(300, 30 * (attempt + 1)), reason=last_err, kind=e.kind)
                    time.sleep(backoff * (attempt + 1))
                finally:
                    s.release()
                    if session is not None:
                        # UNBIND the moment the attempt ends: server_id must
                        # mean "streaming on this server RIGHT NOW", not
                        # "last tried" — see request_stream.
                        session.server_id = None
            raise ServerError(f"all LLM servers failed: {last_err}")
        finally:
            self._status.update({"state": "idle"})

    def request_stream(
        self,
        prompt: str,
        pipeline_id: int = 0,
        max_retries: Optional[int] = None,
        on_token: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        session: Optional[Any] = None,
        min_tier: str = "tiny",
        skill: str = "unknown",
        templated: bool = False,
        engine_key: Optional[str] = None,
        reserve: bool = False,
        max_parallel: Optional[int] = None,
        prepare: Optional[Callable[[], tuple]] = None,
    ) -> tuple:
        """Stream a completion token-by-token (see Server.request_stream).

        `prepare` (optional): called after a server slot is acquired and
        before sending the request; returns ``(prompt, session)`` so an
        engine builds its prompt/session from the current champion only
        when a slot is actually available.  There is NO generation queue:
        waiting pipelines are slot waiters only (no generation number,
        prompt, or session exists until the slot is granted).

        Returns (full_text, server_id).  Raises ServerError when all servers
        fail and GenerationCancelled when `cancel_event` is set mid-stream
        (the failed server is NOT banned for user cancellations).

        `session` (optional): a live-view session object; its `server_id`
        is bound as soon as the server is picked so the GUI can show which
        LLM is streaming before it finishes.

        `engine_key` + `pipeline_id`: the engine's identity + producer
        index identify one pipeline that may use an LLM slot.  `parallel_gens`
        sizes these pipelines = the maximum number of slots the project may
        hold at once; it does NOT prequeue requests.  A slot is granted for
        one generation only, the pipeline calls `prepare()` after the grant
        and builds the prompt from the CURRENT champion, then streams
        immediately.  `reserve=True` (project spec `engine.reserve`) holds
        the endpoint for this pipeline across generations; `max_parallel`
        (project spec `engine.max_parallel`) is an optional extra spend cap.
        The dashboard chip also installs a pool-wide active-generation
        target; existing active generations above it continue, while new
        grants pause until the pool drains below it."""
        retries = max_retries if max_retries is not None else int(self.cfg.llm.get("max_retries", 3))
        backoff = float(self.cfg.llm.get("retry_backoff", 2.0))
        last_err: Optional[str] = None
        # A pool key exists ONLY when the caller is an engine pipeline
        # (engine_key + pipeline_id).  A bare pipeline_id (e.g. LLM repair
        # passes pipeline_id=gen) is a plain caller: it must not count
        # against a project's generations or hold an endpoint.
        pipeline_key = f"{engine_key}|{pipeline_id}" if engine_key else None
        self._status.update({"state": "writing", "last_activity": time.time()})
        prepared = prepare is None
        stream_cancel = cancel_event
        try:
            for attempt in range(retries):
                sid = self._acquire_server(cancel_event=stream_cancel,
                                           session=(session if prepared else None),
                                           min_tier=min_tier, skill=skill,
                                           pipeline_key=pipeline_key,
                                           reserve=reserve,
                                           max_parallel=max_parallel)
                s = self._servers[sid]
                try:
                    if prepare is not None and not prepared:
                        built = prepare()
                        if built is not None:
                            prompt, session = built
                        prepared = True
                        if session is not None:
                            session.server_id = sid
                            session.waiting = False
                            # Slot wait uses the caller's cancel flag (which
                            # includes pipeline retirement); once a generation
                            # is prepared, only its own session/engine stop can
                            # cancel it - shrinking parallel_gens must let it
                            # finish.
                            stream_cancel = getattr(session, "cancel", cancel_event)
                    elif session is not None:
                        session.server_id = sid
                    out = s.request_stream(prompt, on_token=on_token, cancel_event=stream_cancel,
                                           templated=templated)
                    self._status.update({"state": "idle"})
                    self.record_call(sid, skill, self._call_cost(s, prompt, out))
                    return out, sid
                except GenerationCancelled:
                    raise
                except ServerError as e:
                    last_err = str(e)
                    if e.kind == "connection":
                        s.mark_online(False)
                    elif e.kind == "stream":
                        if s.note_stream_failure():
                            s.mark_online(False)
                    elif e.kind == "auth":
                        s.ban(seconds=300, reason=last_err, kind="auth")
                    else:
                        s.ban(seconds=min(300, 30 * (attempt + 1)), reason=last_err, kind=e.kind)
                    time.sleep(backoff * (attempt + 1))
                finally:
                    s.release()
                    self._generation_done(pipeline_key)
                    if session is not None:
                        # UNBIND the moment the stream ends: `server_id` must
                        # mean "streaming on this server RIGHT NOW".  The
                        # retry wait can last minutes in a deep queue — a
                        # session that stayed bound to its failed server
                        # counted toward that server's row with its frozen
                        # tps (the pill's "random tps").  The producer's
                        # finish(server_id=...) re-binds for the finished
                        # display afterwards.
                        session.server_id = None
            raise ServerError(f"all LLM servers failed: {last_err}")
        finally:
            self._status.update({"state": "idle"})

    # -- self-healing: probe NOW when a pipeline is about to stall ---------
    def _kick_reprobe(self, sids: List[str]) -> None:
        """Nothing is usable (all offline / banned / disabled) and a pipeline
        is about to wait: re-probe those endpoints immediately instead of
        leaving the pool dead until the periodic cycle (llm.reprobe_interval,
        default 30 s).  Rate-limited so a stalled pool cannot become a probe
        storm."""
        now = time.time()
        with self._kick_lock:
            if now - self._last_kick < 1.0:
                return
            self._last_kick = now
        threading.Thread(target=self._probe_now, args=(list(sids),),
                         name="kaisen-probe-now", daemon=True).start()

    def _probe_now(self, sids: List[str]) -> None:
        """One-shot probe of the given endpoints (background, best effort).
        A healthy answer also LIFTS bans (see _apply_probe) and wakes the
        parked pipelines waiting on _free_slot."""
        woke = False
        for sid in sids:
            srv = self._servers.get(sid)
            if srv is None:
                continue
            try:
                res = srv._probe()
            except Exception:
                res = (False, "down", "probe raised")
            was_stuck = srv.banned or srv.online is False
            _apply_probe(sid, res)
            woke = woke or (res[0] and was_stuck)
        if woke:
            with self._free_slot:
                self._free_slot.notify_all()

    # -- fair round-robin between projects (generation granularity) --------
    def _need_enter(self, engine_key: str) -> None:
        """A pipeline of `engine_key` wants a slot: join the service queue."""
        with self._lock:
            self._engine_last_wait_at[str(engine_key)] = time.monotonic()
            if self._need.get(engine_key, 0) == 0 \
                    and engine_key not in self._need_order:
                self._need_order.append(engine_key)
            self._need[engine_key] = self._need.get(engine_key, 0) + 1
            with self._free_slot:
                self._free_slot.notify_all()

    def _need_exit(self, engine_key: str) -> None:
        """A pipeline stopped waiting: leave the queue once the engine has no
        other waiting pipeline (an engine with nothing to run must not hold
        the pool's turn)."""
        with self._lock:
            n = self._need.get(engine_key, 1) - 1
            if n > 0:
                self._need[engine_key] = n
                return
            self._need.pop(engine_key, None)
            if engine_key in self._need_order:
                self._need_order.remove(engine_key)

    def _need_turn(self, engine_key: str) -> bool:
        """True when this engine may take a slot (head of the service queue,
        or nobody is queueing).  Called with `self._lock` held."""
        if not self._need_order:
            return True
        return self._need_order[0] == engine_key

    def _need_served(self, engine_key: str) -> None:
        """Send the engine to the back of the queue — the turn is spent by
        the attempt, so an engine that cannot use the free capacity (spend
        cap reached, skill/tier filters the free endpoints out) never blocks
        the engines behind it.  Called with `self._lock` held."""
        if engine_key in self._need_order:
            self._need_order.remove(engine_key)
            self._need_order.append(engine_key)

    def _generation_done(self, pipeline_key: str | None) -> None:
        """One generation finished: drop it from the per-project count and
        wake the waiters so the freed slot is streamed on at once.  An
        OPT-IN reservation is NOT dropped here — that is the point of a
        reserving project."""
        if not pipeline_key:
            return
        engine_key = pipeline_key.split("|", 1)[0]
        with self._lock:
            n = self._live.get(engine_key, 0) - 1
            if n > 0:
                self._live[engine_key] = n
            else:
                self._live.pop(engine_key, None)
        with self._free_slot:
            self._free_slot.notify_all()

    def _acquire_server(
        self,
        cancel_event: Optional[threading.Event] = None,
        session: Optional[Any] = None,
        min_tier: str = "tiny",
        skill: str = "unknown",
        pipeline_key: Optional[str] = None,
        reserve: bool = False,
        max_parallel: int | None = None,
    ) -> str:
        """Wait for a usable server. Busy/banned/disabled servers are
        TRANSIENT states — the caller just waits, the iteration never
        fails for them. Cancellation still wins while waiting."""
        self._status.update({"state": "waiting", "last_activity": time.time()})
        if session is not None:
            session.waiting = True
        engine_key = pipeline_key.split("|", 1)[0] if pipeline_key else None
        if engine_key:
            self._need_enter(engine_key)
        try:
            interval = float(self.cfg.llm.get("pool_wait_interval", 1.0) or 1.0)
            while True:
                sid = self._pick_server(min_tier=min_tier, skill=skill,
                                        pipeline_key=pipeline_key,
                                        reserve=reserve,
                                        max_parallel=max_parallel)
                if sid is not None:
                    # Bind the server the moment it is picked: the live
                    # modal, per-server pill stats, and active_counts all
                    # key on session.server_id WHILE the stream runs.  The
                    # old behavior bound it only in finish() — so a
                    # generating session showed server_id=null, the modal
                    # showed no server name / no live text, and the pill
                    # fell back to stale last_tps ("random tps").
                    if session is not None:
                        session.server_id = sid
                    return sid
                if cancel_event is not None and cancel_event.is_set():
                    raise GenerationCancelled("cancelled while waiting for a free LLM server")
                # FIFO wait like the worker pool: park on the condition and
                # wake the moment a slot frees (release() notifies), with
                # the interval as a safety re-pick in case a slot frees via
                # a path that does not notify (config changes).
                with self._free_slot:
                    self._free_slot.wait(timeout=interval)
        finally:
            if engine_key:
                self._need_exit(engine_key)
            if session is not None:
                session.waiting = False
            self._status.update({"state": "writing", "last_activity": time.time()})

    def _call_cost(self, server: "Server", prompt: str, out: str) -> float:
        """Estimated $ for one call from the per-Mtoken prices."""
        try:
            est = server.estimate(max(1, len(prompt) // 4), max(1, len(out) // 4))
            return float(est.get("cost_usd", 0.0) or 0.0)
        except Exception:
            return 0.0

    @staticmethod
    def _bracket_walk(sids: List[str], start: int, idx_last: int):
        """Yield the endpoints of ONE priority bracket in service order:
        the pipeline's affinity endpoint first (when it belongs to this
        bracket), then the rest in rotation from the bracket cursor.  It is
        a generator on purpose — the caller stops at the first endpoint that
        accepts the slot, so the walk is O(1) while the bracket has room."""
        if idx_last >= 0:
            yield idx_last
        n = len(sids)
        for k in range(n):
            j = (start + k) % n
            if j != idx_last:
                yield j

    def _pick_server(self, min_tier: str = "tiny", skill: Optional[str] = None,
                     pipeline_key: Optional[str] = None,
                     reserve: bool = False,
                     max_parallel: int | None = None) -> Optional[str]:
        """Routing: the LOWEST smartness tier that satisfies the
        requirement, then highest priority.  Among EQUALS (same tier +
        priority — e.g. three identical local boxes), a shared round-robin
        cursor rotates the pool so sequential calls spread across every
        server instead of hammering the first one; current load breaks any
        remaining ties, and busy servers fall through so the pipeline never
        stalls.

        PARALLEL GENERATIONS SHARE THE POOL: `parallel_gens` is the maximum
        number of slots a project may hold at once — NOT a queue of
        generations.  A waiting pipeline is a lightweight slot waiter: it has
        no generation number, prompt or session yet.  When `pipeline_key` is
        given, a slot is granted for ONE attempt and nothing is held between
        generations, so no project can park on the pool.  Only after the
        grant does the caller prepare its prompt from the current champion
        and stream (see `request_stream(prepare=...)`).  Endpoints are chosen
        in priority order, then by this pipeline's last endpoint (KV/prefill
        affinity), then rotation across equal boxes, so `parallel_gens=N`
        spreads over N identical endpoints.  When several PROJECTS contend
        for a smaller pool, the engine at the head of the service queue goes
        first and every attempt sends it to the back: slot turns ROTATE
        between projects instead of the first one taking everything.  A
        project alone in the queue is never held back — nothing is capped
        per project unless it opts in (`max_parallel` = spend cap,
        `reserve` = hold endpoints).  Availability is the live `acquire()`
        (inflight < real capacity), so a freed slot is taken immediately and
        no endpoint idles while work waits.  A pipeline WITHOUT a key (plain
        callers) keeps the per-request pick.

        POOL-WIDE TARGET (`pool_parallel_gens`, set by the dashboard
        PARALLEL GENS chip without `project_id`): caps the TOTAL active
        generations across all projects.  Lowering it never cancels active
        generations; `_pick_server` refuses new grants while
        `sum(_live) >= target`.  Once active drains below the target, the
        normal fair level-fill resumes using `min(configured slots, target)`
        as the slot budget.

        Per-skill model allowlists (config llm.allowlists) HARD-filter the
        candidates — a skill can be pinned to (or banned from) specific
        models or tiers. With config llm.routing = "adaptive", the best
        measured score-per-dollar for THIS skill reorders the eligible
        set (min_tier still applies; cost-first stays the default)."""
        with self._lock:
            rank_min = TIER_RANK.get(min_tier, 0)
            if not self._active_ids:
                return None

# ── parallel generations: SHARED by default, opt-in reserve ──
            if pipeline_key:
                engine_key = pipeline_key.split("|", 1)[0]
                # POOL-WIDE TARGET (dashboard PARALLEL GENS chip): cap the
                # TOTAL active generations across all projects.  If a
                # runtime reduction leaves more generations running than
                # the new target, they all continue; no new grant happens
                # until the active count has drained below the target.
                # Then normal fair level-fill resumes up to the target.
                if self._pool_parallel_gens is not None \
                        and sum(self._live.values()) >= self._pool_parallel_gens:
                    return None
                # FAIR ROUND-ROBIN BETWEEN PROJECTS (one generation per
                # turn): while other projects are queueing, only the head of
                # the service queue may take a free slot.  A project ALONE
                # in the queue is never held back — nothing is capped per
                # project, so its generations take every slot they ask for.
                if not self._need_turn(engine_key):
                    return None
                # OPTIONAL SPEND CAP (`engine.max_parallel`): at most N
                # generations of this project in flight at once.  The
                # attempt spends the turn, so a capped project never blocks
                # the projects behind it.
                if max_parallel is not None \
                        and self._live.get(engine_key, 0) >= int(max_parallel):
                    self._need_served(engine_key)
                    return None
                # STANDARD fair share: all running projects share the
                # configured slots equally.  Without this, the first engine
                # restored grabbed every free slot before the other engines'
                # producer threads started.
                total_slots = 0
                for sid2 in self._active_ids:
                    srv2 = self._servers.get(sid2)
                    if srv2 is not None and srv2.enabled:
                        total_slots += max(1, int(srv2.max_concurrent or 1))
                if self._pool_parallel_gens is not None:
                    total_slots = min(total_slots, self._pool_parallel_gens)
                total_slots = max(1, total_slots)
                # Projects that are waiting for an LLM slot share the
                # pool.  A freshly restored engine also counts for a short
                # startup grace so the first engine cannot grab every slot
                # before its siblings' producers start.  A project busy on
                # shared worker candidates (no waiter) stops holding a share
                # after that grace, so free slots cascade to the next level
                # (1 each, then 2, then 3...).
                now = time.monotonic()
                auto_keys = []
                for k in self._engine_auto:
                    waiting = self._need.get(k, 0) > 0
                    fresh = (self._engine_last_wait_at.get(k, 0.0) == 0.0
                             and now - self._engine_registered_at.get(k, now) <= 10.0)
                    if waiting or fresh:
                        auto_keys.append(k)
                if engine_key not in auto_keys:
                    auto_keys.append(engine_key)
                n_eng = max(1, len(auto_keys))
                floor_share = max(1, total_slots // n_eng)
                ceil_share = max(floor_share, (total_slots + n_eng - 1) // n_eng)
                live_now = self._live.get(engine_key, 0)
                # Everyone gets floor_share before anyone gets an extra
                # slot; extras are capped at ceil_share.  On 13 slots / 8
                # running projects this is 2/2/2/2/2/1/1/1, never 6 projects
                # taking 2 each while the last project waits at 0.
                if live_now >= ceil_share:
                    self._need_served(engine_key)
                    return None
                if live_now >= floor_share and any(
                        self._live.get(k, 0) < floor_share
                        for k in auto_keys if k != engine_key):
                    self._need_served(engine_key)
                    return None
                # OPT-IN RESERVATION (`engine.reserve: true`): this project
                # HOLDS its endpoint across generations, so its pipelines
                # always have a server.  Held slots are off-limits to every
                # other project until the engine stops/pauses/shrinks.
                if reserve:
                    held = self._hold.get(pipeline_key)
                    if held and held in self._servers:
                        hs = self._servers[held]
                        if hs.banned or not hs.enabled or hs.online is False \
                                or TIER_RANK.get(hs.tier, 1) < rank_min:
                            self._hold_drop(pipeline_key)   # stale hold
                        elif hs.acquire():
                            self._live[engine_key] = \
                                self._live.get(engine_key, 0) + 1
                            self._need_served(engine_key)
                            return held
                        else:
                            # Held endpoint is streaming: WAIT with the hold
                            # kept (popping would churn on every busy slot).
                            self._need_served(engine_key)
                            return None
                # Endpoint choice: PRIORITY BRACKETS in order (a higher
                # bracket is exhausted before the next), and inside the
                # bracket this pipeline's last endpoint first (a llama.cpp
                # box that already holds its KV keeps the prefill), then the
                # bracket's ROTATION cursor — never stacking N generations
                # on the first endpoint.  The bracket list is precomputed
                # (see _rebuild_layout), so a pick costs O(1)-ish instead of
                # sorting the whole pool: that is what lets the pool drive
                # hundreds of endpoints.
                self._ensure_layout()
                last = self._last.get(pipeline_key)
                granted: str | None = None
                any_usable = False
                stalled: List[str] = []
                for br in self._layout:
                    if br["tier"] < rank_min:
                        continue
                    sids = br["sids"]
                    n_sids = len(sids)
                    start = br["cursor"] % n_sids
                    idx_last = br["pos"].get(last, -1)
                    # LAZY walk: affinity first (O(1)), then the bracket's
                    # rotation from its cursor — it touches ONE endpoint per
                    # step and stops at the first that takes the slot, so a
                    # free slot costs O(1) instead of an O(N) sweep.  Only a
                    # genuinely saturated bracket walks its whole length, and
                    # that is exactly when "no free slot" must be established.
                    for j in self._bracket_walk(sids, start, idx_last):
                        sid = sids[j]
                        srv = self._servers[sid]
                        if srv.banned or not srv.enabled or srv.online is False:
                            stalled.append(sid)
                            continue
                        any_usable = True
                        if skill and not self._allowed(sid, skill):
                            continue
                        if self._held_count.get(sid, 0) >= srv._capacity:
                            continue            # reserved by another project
                        if srv.acquire():
                            granted = sid
                            br["cursor"] = (j + 1) % n_sids
                            break
                    if granted is not None:
                        break
                self._need_served(engine_key)      # spend the turn
                if granted is None:
                    if not any_usable and stalled:
                        # Every endpoint is offline/banned/disabled — probe
                        # them now rather than waiting for the cycle.
                        self._kick_reprobe(stalled)
                    return None                    # no free slot: wait
                self._last[pipeline_key] = granted
                if reserve:
                    self._hold_add(pipeline_key, granted)
                self._live[engine_key] = self._live.get(engine_key, 0) + 1
                self._rr += 1
                return granted
            # ── plain callers (repair / suggest / deepwork): per-request
            # pick over the live candidates.  This candidate list and the
            # shared round-robin cursor are built ONLY here — the parallel
            # generations above work off the precomputed brackets.
            candidates = [s for s in self._active_ids
                          if s in self._servers and self._servers[s].online is not False]
            if skill:
                candidates = [s for s in candidates if self._allowed(s, skill)]
            if not candidates:
                # Nothing usable: probe the active set before giving up (a
                # repair/suggest call must not sit out a 30 s reprobe cycle).
                self._kick_reprobe(list(self._active_ids))
                return None
            # Round-robin among equals: distance of each candidate from the
            # shared cursor position in pool order.  The smallest offset is
            # picked and the cursor advances on every successful acquire, so
            # identical servers get their turns in sequence.
            n = len(candidates)
            pos = {sid: i for i, sid in enumerate(candidates)}
            rot = lambda sid: (self._rr - pos[sid]) % n

            adaptive = str(self.cfg.llm.get("routing", "cost")).lower() == "adaptive"

            # Measured responsiveness: among servers of the SAME tier and
            # priority, ROUND-ROBIN spreads the load so every server's slots
            # get used (the whole pool is the throughput ceiling).  A box is
            # only DEPRIORITIZED when it is a genuine wedge — its measured
            # average is dramatically worse than the group's fast servers
            # (the original bug: one llama.cpp wedge taking minutes for a
            # call its peers finish in 0.2s).  A modest spread (106s vs
            # 157s, same gpt-oss class) must NOT override rotation, or the
            # fastest box saturates and the others' slots sit idle — the
            # field symptom of only ~0.1 req/s against a 7-slot pool.
            def _wedge(sid: str) -> float:
                st = (self._servers[sid]._stats or {})
                reqs = int(st.get("requests") or 0)
                total = float(st.get("total_seconds") or 0.0)
                if reqs < 3 or total <= 0:
                    return 0.0  # unmeasured = no assumption
                return total / reqs

            # Wedge threshold: a server is pathological only if it is BOTH
            # much slower than the group's best (>=3x) and absolutely slow
            # (>=30s avg, so a genuinely-fast cluster is never penalized).
            _MIN = float("inf")
            for sid in candidates:
                a = _wedge(sid)
                if a > 0:
                    _MIN = min(_MIN, a)

            def _wedge_penalty(sid: str) -> int:
                a = _wedge(sid)
                if a <= 0:
                    return 0
                return 1 if (_MIN > 0 and a >= 3 * _MIN and a >= 30.0) else 0

            if adaptive and skill:
                # best measured quality-per-dollar for this skill first
                # (cost 0 local servers: cost floor keeps the order stable).
                ordered = sorted(
                    candidates,
                    key=lambda sid: (
                        -self._skill_quality(sid, skill) /
                        max(self._skill_cost(sid), 0.0001),
                        TIER_RANK.get(self._servers[sid].tier, 1),
                        -int(getattr(self._servers[sid], "priority", 1) or 1),
                        _wedge_penalty(sid),   # only a genuine wedge falls back
                        self._servers[sid].inflight,
                        rot(sid),              # otherwise spread across equals
                    ),
                )
            else:
                ordered = sorted(
                    candidates,
                    key=lambda sid: (
                        TIER_RANK.get(self._servers[sid].tier, 1),
                        -int(getattr(self._servers[sid], "priority", 1) or 1),
                        _wedge_penalty(sid),   # only a genuine wedge falls back
                        self._servers[sid].inflight,
                        rot(sid),              # otherwise spread across equals
                    ),
                )
            for sid in ordered:
                s = self._servers[sid]
                if s.banned or not s.enabled or s.busy:
                    continue
                if TIER_RANK.get(s.tier, 1) >= rank_min and s.acquire():
                    self._rr += 1
                    return sid
            # Requirement unsatisfiable (all qualifying servers busy):
            # fall back to any usable server rather than stalling.
            for _ in range(len(candidates) * 2):
                self._rr = (self._rr + 1) % len(candidates)
                sid = candidates[self._rr]
                s = self._servers[sid]
                if not s.banned and s.enabled and s.acquire():
                    return sid
            return None

    def release(self, sid: str) -> None:
        s = self._servers.get(sid)
        if s:
            s.release()
        # Wake the FIFO wait queue: a slot just freed.
        with self._free_slot:
            self._free_slot.notify_all()

    def _hold_add(self, pipeline_key: str, sid: str) -> None:
        """Record a RESERVED endpoint for a pipeline (opt-in
        `engine.reserve`) and keep the per-endpoint count the allocator
        reads.  Called with `self._lock` held."""
        if pipeline_key not in self._hold:
            self._held_count[sid] = self._held_count.get(sid, 0) + 1
        self._hold[pipeline_key] = sid

    def _hold_drop(self, pipeline_key: str) -> None:
        """Drop one reservation (called with `self._lock` held)."""
        sid = self._hold.pop(pipeline_key, None)
        if sid is not None:
            left = self._held_count.get(sid, 1) - 1
            if left > 0:
                self._held_count[sid] = left
            else:
                self._held_count.pop(sid, None)

    def release_pipeline_slots(self, engine_key: str) -> None:
        """An engine stopped/paused: drop its endpoint RESERVATIONS (opt-in
        `engine.reserve`) and affinity hints, and clear its in-flight count.
        Without this a dead engine's reservations would keep endpoints out
        of reach forever."""
        with self._lock:
            prefix = f"{engine_key}|"
            for k in [k for k in self._hold if k.startswith(prefix)]:
                self._hold_drop(k)
            for k in [k for k in self._last if k.startswith(prefix)]:
                self._last.pop(k, None)
            self._live.pop(engine_key, None)

    def release_pipeline_slot(self, engine_key: str, pipeline_id: int) -> None:
        """One pipeline retired (parallel-generation shrink): drop its
        reservation and affinity hint."""
        with self._lock:
            key = f"{engine_key}|{pipeline_id}"
            self._hold_drop(key)
            self._last.pop(key, None)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self._status.get("state", "idle"),
                "last_activity": self._status.get("last_activity"),
                "active_ids": list(self._active_ids),
                "servers": [self._servers[s].snapshot() for s in sorted(self._servers)],
                # The scoreboard drives routing only in "adaptive" mode, so
                # the GUI must be able to say which mode is live instead of
                # advertising a mode the operator never turned on.
                "routing": str(self.cfg.llm.get("routing", "cost") or "cost").lower(),
                "allowlists": dict(self.cfg.llm.get("allowlists") or {}),
                # Endpoint affinity per parallel generation ("engine|pid" ->
                # last endpoint streamed on) — telemetry, not a quota.
                "pipeline_slots": dict(self._last),
                # OPT-IN reservations (engine.reserve): endpoints held out of
                # the shared pool for a project.
                "reserved_slots": dict(self._hold),
                # Fair service queue: which project's generation waits for
                # the next slot (head first).
                "service_queue": list(self._need_order),
                "live_generations": dict(self._live),
            }


def get_orchestrator() -> ModelOrchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = ModelOrchestrator()
    return _orchestrator


_orchestrator: ModelOrchestrator | None = None
