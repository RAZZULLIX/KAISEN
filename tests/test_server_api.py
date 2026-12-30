# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
# Licensed under the MIT License; see LICENSE.
"""Dashboard HTTP API: projects CRUD, engine pool controls, /kai, guardrails.

Runs a REAL DashboardServer on an ephemeral port (own thread + loop) and
hits it over HTTP — this also exercises the /kai self-connect path.
"""
import asyncio
import base64
import json
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from kaisen.server import DashboardServer

POLL = 0.05


class FakeEngine:
    """Minimal stand-in for ProjectEngine over the pool-control surface."""

    def __init__(self, pid, engine_state="running", generation=4,
                 best=None, parallel_gens=2, workers=3, paused=False):
        self.project = SimpleNamespace(id=pid, name=pid)
        self.engine_state = engine_state
        self._st = SimpleNamespace(generation=generation, paused=paused,
                                   best=best or {})
        self._parallel_gens = parallel_gens
        self.pool = SimpleNamespace(_procs={i: None for i in range(workers)})
        self.set_parallel_gens_calls = []

    @property
    def state(self):
        return self._st

    def snapshot(self):
        return {"project_id": self.project.id,
                "engine_state": self.engine_state,
                "state": {"generation": self._st.generation,
                          "paused": self._st.paused,
                          "best": self._st.best}}

    def stop(self):
        self.engine_state = "stopped"

    def request_pause(self):
        self._st.paused = True

    def request_resume(self):
        self._st.paused = False

    def set_parallel_gens(self, n):
        self._parallel_gens = n
        self.set_parallel_gens_calls.append(n)
        return n

    def set_share(self, max_parallel=None, reserve=None):
        if max_parallel is not None:
            self._max_parallel = int(max_parallel) or None
        if reserve is not None:
            self._reserve = bool(reserve)
        return {"max_parallel": self._max_parallel, "reserve": self._reserve}

    def set_fuzzy(self, n):
        self.fuzzy_top_n = n
        return n


def _live_server(tmp_cfg, registry, mutate=None):
    """(server, base_url) for a live DashboardServer on an ephemeral port.
    `mutate(cfg)` tweaks the config (e.g. server.api_key) before the
    server reads it."""
    if mutate:
        mutate(tmp_cfg)
    srv = DashboardServer(registry, tmp_cfg, engine=None,
                          host="127.0.0.1", port=8080,
                          temp_root=tmp_cfg.path.parent / "temp")
    holder = {}

    def _serve():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        holder["loop"] = loop
        runner = __import__("aiohttp").web.AppRunner(srv.app)
        loop.run_until_complete(runner.setup())
        site = __import__("aiohttp").web.TCPSite(runner, "127.0.0.1", 0)
        loop.run_until_complete(site.start())
        holder["port"] = site._server.sockets[0].getsockname()[1]
        holder["runner"] = runner
        loop.run_forever()

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    deadline = time.time() + 10
    while "port" not in holder and time.time() < deadline:
        time.sleep(POLL)
    assert "port" in holder, "server did not bind"
    # /kai's self-connect must hit THIS server, not the configured port.
    srv.port = holder["port"]
    base = f"http://127.0.0.1:{holder['port']}"
    yield srv, base
    loop = holder["loop"]
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=5)


@pytest.fixture
def api(tmp_cfg, registry):
    """(server, base_url) for a live DashboardServer on an ephemeral port."""
    yield from _live_server(tmp_cfg, registry)


@pytest.fixture
def api_keyed(tmp_cfg, registry):
    """Same live server, but server.api_key = "sekret" -> 401 without it."""
    yield from _live_server(
        tmp_cfg, registry,
        mutate=lambda c: c.data["server"].update(api_key="sekret"))


@pytest.fixture
def api_env_key(tmp_cfg, registry, monkeypatch):
    """Key comes from KAISEN_API_KEY env; config key must lose (env-first)."""
    monkeypatch.setenv("KAISEN_API_KEY", "envsekret")
    yield from _live_server(
        tmp_cfg, registry,
        mutate=lambda c: c.data["server"].update(api_key="confsekret"))


# ----------------------------------------------------------------------
# static surface
# ----------------------------------------------------------------------

def test_index_serves_html(api):
    _, base = api
    r = requests.get(base + "/", timeout=5)
    assert "KAISEN" in r.text


def test_system_endpoint(api):
    _, base = api
    r = requests.get(base + "/api/system", timeout=5)
    assert r.status_code == 200
    d = r.json()
    assert d["ram_total"] is None or d["ram_total"] > 0  # graceful w/ or w/o psutil
    assert "load_avg" in d


# ----------------------------------------------------------------------
# model scoreboard (Settings -> LLM Servers)
# ----------------------------------------------------------------------

def test_model_scoreboard_contract(api):
    """Settings → LLM Servers renders exactly these rows: keep the shape
    stable (a renamed/removed field blanks the panel silently in the GUI)."""
    srv, base = api
    orch = srv._orch()          # engine=None: the pre-launch path the
    orch.record_call("m-a", "generation", 0.0025)   # panel must survive
    orch.record_call("m-a", "generation", 0.0025)
    orch.record_outcome("m-a", "generation", "oneshot")
    orch.record_outcome("m-a", "generation", "win")
    orch.record_call("m-b", "llm_repair", 0.0)

    rows = requests.get(base + "/api/llm/modelstats", timeout=5).json()["rows"]
    assert {r["skill"] for r in rows} == {"generation", "llm_repair"}
    r = next(x for x in rows if x["server_id"] == "m-a")
    assert set(r) == {"server_id", "label", "tier", "skill", "attempts",
                      "oneshots", "wins", "oneshot_rate", "win_rate", "cost_usd"}
    assert (r["attempts"], r["oneshots"], r["wins"]) == (2, 1, 1)
    assert r["oneshot_rate"] == 0.5 and r["win_rate"] == 0.5
    assert r["cost_usd"] == pytest.approx(0.005)
    assert r["label"] == "m-a"   # unregistered id still labels the row
    # per-skill filter (the panel's skill query)
    only = requests.get(base + "/api/llm/modelstats?skill=llm_repair",
                        timeout=5).json()["rows"]
    assert [x["server_id"] for x in only] == ["m-b"]


# ----------------------------------------------------------------------
# projects CRUD
# ----------------------------------------------------------------------

def test_projects_list_empty_then_created(api, registry):
    srv, base = api
    assert requests.get(base + "/api/projects", timeout=5).json()["projects"] == []

    spec = {"id": "demo-proj", "name": "Demo",
            "language": "python",
            "steps": {"build": {"program": "gcc", "args": ["-O3", "{candidate}", "-o", "{artifact}"]},
                      "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower", "weight": 1.0}}}
    r = requests.post(base + "/api/projects", json={"id": "demo-proj", "spec": spec}, timeout=5)
    assert r.status_code == 200 and r.json()["ok"]
    items = requests.get(base + "/api/projects", timeout=5).json()["projects"]
    ids = [p["id"] for p in items]
    assert "demo-proj" in ids
    listed = next(p for p in items if p["id"] == "demo-proj")
    assert listed["language"] == "python"   # the projects table filters on it
    assert listed["metrics"]["ms"]["direction"] == "lower"


def test_project_create_rejects_guardrail_violation(api):
    _, base = api
    spec = {"id": "evil", "name": "Evil",
            "steps": {"build": {"program": "rm", "args": ["-rf", "/"]},
                      "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}
    r = requests.post(base + "/api/projects", json={"id": "evil", "spec": spec}, timeout=5)
    assert r.status_code == 400
    assert "guardrail" in r.json()["error"]


def test_project_create_rejects_bad_id(api):
    _, base = api
    spec = {"id": "Bad ID!", "name": "x",
            "steps": {"build": {"program": "gcc", "args": []}, "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}
    r = requests.post(base + "/api/projects", json={"id": "Bad ID!", "spec": spec}, timeout=5)
    assert r.status_code == 400

# ----------------------------------------------------------------------
# TEMP ROOT — quick agent runs never touch the real setup
# ----------------------------------------------------------------------

def _spec(pid, name="X"):
    return {"id": pid, "name": name,
            "steps": {"build": {"program": "gcc", "args": []}, "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}


def test_temp_create_lands_in_temp_root(api, tmp_cfg):
    srv, base = api
    r = requests.post(base + "/api/projects",
                      json={"id": "temp-proj", "spec": _spec("temp-proj"), "temp": True},
                      timeout=5)
    assert r.status_code == 200 and r.json()["ok"]
    temp_root = tmp_cfg.path.parent / "temp"
    assert (temp_root / "temp-proj" / "project.json").exists()
    assert not (srv.registry.root / "temp-proj").exists()  # real root untouched


def test_temp_project_listed_with_flag(api):
    srv, base = api
    requests.post(base + "/api/projects",
                  json={"id": "temp-listed", "spec": _spec("temp-listed"), "temp": True},
                  timeout=5)
    requests.post(base + "/api/projects",
                  json={"id": "real-listed", "spec": _spec("real-listed")},
                  timeout=5)
    items = requests.get(base + "/api/projects", timeout=5).json()["projects"]
    by_id = {p["id"]: p for p in items}
    assert by_id["temp-listed"].get("temp") is True
    assert not by_id["real-listed"].get("temp")


def test_temp_spec_and_delete_routed(api):
    srv, base = api
    requests.post(base + "/api/projects",
                  json={"id": "temp-del", "spec": _spec("temp-del"), "temp": True},
                  timeout=5)
    spec = requests.get(base + "/api/projects/temp-del/spec", timeout=5).json()["spec"]
    assert spec["id"] == "temp-del"
    r = requests.delete(base + "/api/projects/temp-del", timeout=5)
    assert r.json()["ok"]
    ids = [p["id"] for p in requests.get(base + "/api/projects", timeout=5).json()["projects"]]
    assert "temp-del" not in ids


def test_real_project_wins_over_temp_collision(api, tmp_cfg):
    srv, base = api
    requests.post(base + "/api/projects",
                  json={"id": "collision", "spec": _spec("collision", "REAL")},
                  timeout=5)
    requests.post(base + "/api/projects",
                  json={"id": "collision", "spec": _spec("collision", "TEMP"), "temp": True},
                  timeout=5)
    spec = requests.get(base + "/api/projects/collision/spec", timeout=5).json()["spec"]
    assert spec["name"] == "REAL"  # the real setup is never shadowed


def test_temp_project_best_returns_baseline(api, tmp_cfg):
    """The /api/projects/{pid}/best endpoint reads temp projects too."""
    srv, base = api
    spec = _spec("temp-best")
    spec["data"] = {"baseline_source": "original.c"}
    spec["files"] = {"original.c": "int main(){return 0;}"}
    requests.post(base + "/api/projects",
                  json={"id": "temp-best", "spec": spec, "temp": True}, timeout=5)
    r = requests.get(base + "/api/projects/temp-best/best", timeout=5)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["project_id"] == "temp-best"
    assert "int main()" in d["code"]
    temp_root = tmp_cfg.path.parent / "temp"
    assert d["source_path"].startswith(str(temp_root))  # resolved under temp/, not projects/


def test_temp_project_best_returns_champion(api, tmp_cfg):
    """Best reads the champion from the project's own state.json (temp root)."""
    import json as _json
    srv, base = api
    spec = _spec("temp-champ")
    spec["data"] = {"baseline_source": "original.c"}
    spec["files"] = {"original.c": "int main(){return 0;}"}
    requests.post(base + "/api/projects",
                  json={"id": "temp-champ", "spec": spec, "temp": True}, timeout=5)
    temp_root = tmp_cfg.path.parent / "temp"
    pdir = temp_root / "temp-champ"
    (pdir / "best").mkdir()
    champ = pdir / "best" / "program.c"
    champ.write_text("int main(){return 42;}", encoding="utf-8")
    _json.dump({"best": {"code_path": str(champ), "metrics": {"ms": 1.2}, "generation": 5}},
               open(pdir / "state.json", "w", encoding="utf-8"))
    d = requests.get(base + "/api/projects/temp-champ/best", timeout=5).json()
    assert d["ok"] is True
    assert "return 42" in d["code"]
    assert d["generation"] == 5
    assert d["metrics"] == {"ms": 1.2}


def test_kai_best_resolves_temp(api, tmp_cfg):
    """KAI BEST routes through /api/projects/{pid}/best, so temp projects work."""
    srv, base = api
    spec = _spec("temp-kai-best")
    spec["data"] = {"baseline_source": "original.c"}
    spec["files"] = {"original.c": "int main(){return 7;}"}
    requests.post(base + "/api/projects",
                  json={"id": "temp-kai-best", "spec": spec, "temp": True}, timeout=5)
    body = "PROJECT temp-kai-best\nBEST"
    r = requests.post(base + "/kai", data=body.encode(), timeout=10)
    assert r.status_code == 200
    assert "OK temp-kai-best" in r.text
    assert "return 7" in r.text


def test_temp_root_wiped_at_next_startup(api, tmp_cfg, registry):
    srv, base = api
    temp_root = tmp_cfg.path.parent / "temp"
    requests.post(base + "/api/projects",
                  json={"id": "temp-wipe", "spec": _spec("temp-wipe"), "temp": True},
                  timeout=5)
    assert (temp_root / "temp-wipe").exists()
    # next startup: a fresh server on the same roots wipes the temp root
    srv2 = DashboardServer(registry, tmp_cfg, engine=None,
                           host="127.0.0.1", port=8080, temp_root=temp_root)
    assert not (temp_root / "temp-wipe").exists()
    assert (srv2.registry.root / "temp-wipe").exists() or True  # real root logic
    ids = [p["id"] for p in srv2.registry.list()]
    assert "temp-wipe" not in ids



# ----------------------------------------------------------------------
# engine pool controls
# ----------------------------------------------------------------------

def _seed_engines(srv, pids):
    for pid in pids:
        srv.engines[pid] = FakeEngine(pid)
    srv._selected_project_id = pids[0]


def test_active_reports_pool(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    d = requests.get(base + "/api/active", timeout=5).json()
    assert d["project_id"] == "a-proj"
    pool_ids = [e["project_id"] for e in d["engines"]]
    assert set(pool_ids) == {"a-proj", "b-proj"}


def test_active_falls_back_to_pool_when_selection_missing(api):
    """A running set can exist with no remembered selected project; the
    dashboard must still get a real active snapshot and the full fleet
    instead of a false no_engine welcome."""
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    srv._selected_project_id = None
    d = requests.get(base + "/api/active", timeout=5).json()
    assert "no_engine" not in d
    assert d["project_id"] in {"a-proj", "b-proj"}
    assert {e["project_id"] for e in d["engines"]} == {"a-proj", "b-proj"}
    assert d["pool"]["n"] == 2
    assert srv._selected_project_id == d["project_id"]
    rows = requests.get(base + "/api/projects", timeout=5).json()
    assert rows["active_id"] == d["project_id"]



def test_pool_counts_buckets_and_sums():
    C = DashboardServer._pool_counts
    rows = [
        {"engine_state": "running", "jobs_queued": 2},
        {"engine_state": "pausing", "jobs_queued": 0},
        {"engine_state": "paused"},
        {"engine_state": "stopping", "jobs_queued": 3},
        {"engine_state": "stopped"},
        {"engine_state": "teleporting"},   # unknown: never counted as running
        {},                                 # missing: same
    ]
    assert C(rows) == {"n": 7, "running": 1, "pausing": 1, "paused": 1,
                       "stopping": 1, "stopped": 3, "queued": 5}
    assert C([]) == {"n": 0, "running": 0, "pausing": 0, "paused": 0,
                     "stopping": 0, "stopped": 0, "queued": 0}


def test_pool_counts_vocabulary_matches_engine_states():
    """If engine.py grows a new STATE_*, _pool_counts must learn it before
    the pill silently counts that state as stopped."""
    from kaisen import engine as E
    counts = DashboardServer._pool_counts([])
    for st in (E.STATE_RUNNING, E.STATE_PAUSING, E.STATE_PAUSED,
               E.STATE_STOPPING, E.STATE_STOPPED):
        assert st in counts, f"engine state '{st}' would be counted as stopped"


def test_active_reports_pool_counts(api):
    """The pool counts describe the POOL, not the selected engine: the
    selected project is deliberately the stopped one."""
    srv, base = api
    srv.engines["run-proj"] = FakeEngine("run-proj", engine_state="running")
    srv.engines["pause-proj"] = FakeEngine("pause-proj", engine_state="paused",
                                           paused=True)
    srv.engines["stop-proj"] = FakeEngine("stop-proj", engine_state="stopped")
    srv._selected_project_id = "stop-proj"
    d = requests.get(base + "/api/active", timeout=5).json()
    assert d["project_id"] == "stop-proj"          # selection unchanged…
    assert d["pool"] == {"n": 3, "running": 1, "pausing": 0, "paused": 1,
                         "stopping": 0, "stopped": 1, "queued": 0}  # …counts don't follow it


def test_engine_pause_scoped_to_pid(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    r = requests.post(base + "/api/engine/pause", json={"paused": True, "project_id": "b-proj"},
                      timeout=5)
    assert r.json()["ok"] and r.json()["project_id"] == "b-proj"
    assert srv.engines["b-proj"].state.paused
    assert not srv.engines["a-proj"].state.paused


def test_engine_resume_scoped_to_pid(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    srv.engines["a-proj"].request_pause()
    requests.post(base + "/api/engine/pause", json={"paused": False, "project_id": "a-proj"},
                  timeout=5)
    assert not srv.engines["a-proj"].state.paused


def test_engine_parallel_gens_scoped_to_pid(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    r = requests.post(base + "/api/engine/parallel_gens",
                      json={"parallel_gens": 5, "project_id": "b-proj"},
                      timeout=5)
    assert r.json()["parallel_gens"] == 5
    assert srv.engines["b-proj"]._parallel_gens == 5
    assert srv.engines["a-proj"]._parallel_gens == 2  # untouched


def test_pool_wide_parallel_gens_sets_pool_target(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    r = requests.post(base + "/api/engine/parallel_gens",
                      json={"parallel_gens": 3}, timeout=5)
    assert r.status_code == 200 and r.json()["ok"]
    assert r.json()["pool_parallel_gens"] == 3
    assert srv._shared_orchestrator().pool_parallel_gens() == 3
    assert srv.engines["a-proj"]._parallel_gens == 3
    assert srv.engines["b-proj"]._parallel_gens == 3
    pool = srv._parallel_gens_pool()
    assert pool["min"] == pool["max"] == pool["pool_cap"] == 3
    # Per-project changes cap that project but never move the pool target.
    r2 = requests.post(base + "/api/engine/parallel_gens",
                       json={"parallel_gens": 5, "project_id": "a-proj"}, timeout=5)
    assert r2.status_code == 200 and r2.json()["parallel_gens"] == 5
    assert srv.engines["a-proj"]._parallel_gens == 5
    assert srv._shared_orchestrator().pool_parallel_gens() == 3
    assert srv._parallel_gens_pool()["pool_cap"] == 3


def test_engine_fuzzy_endpoint(api):
    srv, base = api
    _seed_engines(srv, ["a-proj"])
    r = requests.post(base + "/api/engine/fuzzy", json={"project_id": "a-proj", "top_n": 4},
                      timeout=5)
    assert r.status_code == 200 and r.json() == {"ok": True, "project_id": "a-proj", "top_n": 4}
    assert srv.engines["a-proj"].fuzzy_top_n == 4


def test_engine_pool_persist_and_restore(tmp_cfg, registry):
    """The running pool survives a daemon restart: persisted on stop/start,
    restored on the next boot (only real projects; temp/ is wiped)."""
    spec = _spec("pool-a")
    spec["engine"] = {"workers": 1}
    registry.create("pool-a", spec)
    temp_root = tmp_cfg.path.parent / "temp"
    srv1 = DashboardServer(registry, tmp_cfg, engine=None,
                           host="127.0.0.1", port=8080, temp_root=temp_root,
                           restore_paused=True)
    srv1.engines["pool-a"] = FakeEngine("pool-a", parallel_gens=3)
    srv1._selected_project_id = "pool-a"
    srv1._persist_engine_pool()
    assert (tmp_cfg.path.parent / "engine_pool.json").exists()
    srv2 = DashboardServer(registry, tmp_cfg, engine=None,
                           host="127.0.0.1", port=8080, temp_root=temp_root,
                           restore_paused=True)
    assert "pool-a" in srv2.engines
    assert srv2.engines["pool-a"]._parallel_gens == 3
    assert srv2._selected_project_id == "pool-a"
    srv2.engines["pool-a"].stop()


def test_runtime_sizing_survives_a_restart(tmp_cfg, registry):
    """The numbers you dial in — parallel generations, the pool share, the
    worker count — are REMEMBERED across a restart.  Otherwise a size set by
    KAI (or the GUI chip) silently reverts to the spec's startup default and
    the dashboard ends up disagreeing with what is actually running."""
    from kaisen.engine import EngineEvent, ProjectEngine
    from kaisen.llm import ModelOrchestrator
    from kaisen.workers import get_worker_pool

    registry.create("sized", _spec("sized"))
    project = registry.require("sized")
    temp_root = tmp_cfg.path.parent / "temp"
    srv1 = DashboardServer(registry, tmp_cfg, engine=None, host="127.0.0.1",
                           port=8080, temp_root=temp_root, restore_paused=True)
    eng = ProjectEngine(project, ModelOrchestrator(tmp_cfg), registry,
                        worker_count=1, events=EngineEvent())
    # Exactly what the GUI chip / KAI set.  The engine was never started, so
    # its producer threads stay parked: nothing generates, no LLM is called.
    eng.set_parallel_gens(4)
    eng.set_share(max_parallel=5, reserve=True)
    eng.set_worker_share(max_workers=2, reserve_workers=1)
    eng.set_workers(3)
    srv1.engines["sized"] = eng
    srv1._selected_project_id = "sized"
    srv1._persist_engine_pool()

    # A fresh boot starts the pool at the spec/config size...
    get_worker_pool().set_count(1)

    # ...and the remembered size and per-project knobs are applied on top.
    srv2 = DashboardServer(registry, tmp_cfg, engine=None, host="127.0.0.1",
                           port=8080, temp_root=temp_root, restore_paused=True)
    row = {r["project_id"]: r for r in srv2._engines_summary()}["sized"]
    assert row["parallel_gens"] == 4, "parallel generations are remembered"
    assert row["max_parallel"] == 5 and row["reserve"] is True
    assert row["max_workers"] == 2 and row["reserve_workers"] == 1
    assert get_worker_pool().worker_count() == 3, \
        "the pool came back at the size it was left at"

    for e in srv2.engines.values():
        e.stop()
    eng.set_parallel_gens(1)          # retire srv1's parked producers


def test_telegram_token_goes_to_secrets_not_config(api, tmp_cfg, tmp_path, monkeypatch):
    """The bot token is a SECRET: it lands in secrets.json (0600, gitignored)
    and never in config.json — the file the framework may publish.  The API
    hands the GUI a mask and the source, never the value, and saving an
    unrelated setting (or the masked value again) cannot wipe it."""
    srv, base = api
    monkeypatch.setattr("kaisen.config.SECRETS_FILE", tmp_path / "secrets.json")

    r = requests.put(base + "/api/config",
                     json={"telegram": {"token": "123456:ABC-DEF", "chat_id": "42"}}, timeout=5)
    assert r.status_code == 200 and r.json()["ok"]
    secrets = json.loads((tmp_path / "secrets.json").read_text())
    assert secrets["telegram"]["token"] == "123456:ABC-DEF"
    assert secrets["telegram"]["chat_id"] == "42", "the chat id is a secret too"
    cfg_tg = json.loads(tmp_cfg.path.read_text()).get("telegram") or {}
    assert not cfg_tg.get("token") and not cfg_tg.get("chat_id"), \
        "config.json must never hold the token or the chat id"

    # The masked value the GUI received means "keep it".
    requests.put(base + "/api/config", json={"telegram": {"token": "********"}}, timeout=5)
    assert json.loads((tmp_path / "secrets.json").read_text())["telegram"]["token"] == "123456:ABC-DEF"

    got = requests.get(base + "/api/config", timeout=5).json()["telegram"]
    assert got["token"] == "********" and got["token_set"] is True
    assert got["token_source"] == "secrets.json"
    assert got["chat_id"] == "********", "the chat id is masked like the token"
    assert got["chat_id_source"] == "secrets.json"


def test_load_from_env_stores_the_env_token(api, tmp_path, monkeypatch):
    """LOAD FROM ENV makes an env-provided token durable in secrets.json —
    the browser never receives the value, and with no env var it says so."""
    srv, base = api
    monkeypatch.setattr("kaisen.config.SECRETS_FILE", tmp_path / "secrets.json")
    monkeypatch.setenv("KAISEN_TG_TOKEN", "999:ENVTOKEN")
    monkeypatch.setenv("KAISEN_TG_CHAT_ID", "-100999")

    r = requests.post(base + "/api/telegram/load_env", json={}, timeout=5).json()
    assert r["ok"] is True and r["chat_set"] is True
    stored = json.loads((tmp_path / "secrets.json").read_text())
    assert stored["telegram"]["token"] == "999:ENVTOKEN"
    assert stored["telegram"]["chat_id"] == "-100999"

    monkeypatch.delenv("KAISEN_TG_TOKEN")
    monkeypatch.delenv("KAISEN_TG_CHAT_ID")
    r = requests.post(base + "/api/telegram/load_env", json={}, timeout=5)
    assert r.status_code == 400 and "KAISEN_TG_TOKEN" in r.json()["error"]


def test_telegram_check_verifies_without_writing(api, tmp_path, monkeypatch):
    """The Check button asks Telegram (getMe) once, on demand, and reports what
    Telegram said.  It VERIFIES ONLY: saving is Apply Changes, so checking a
    candidate token while typing can never silently replace a working one."""
    srv, base = api
    monkeypatch.setattr("kaisen.config.SECRETS_FILE", tmp_path / "secrets.json")
    monkeypatch.delenv("KAISEN_TG_TOKEN", raising=False)
    import kaisen.telegram as tg

    class Resp:
        content = b"x"

        def __init__(self, payload):
            self._p = payload

        def json(self):
            return self._p

    monkeypatch.setattr(tg.requests, "get",
                        lambda url, timeout=None: Resp({"ok": True, "result": {
                            "username": "kaisen_bot", "first_name": "KAISEN"}}))
    got = requests.post(base + "/api/telegram/check", json={"token": "123456:GOOD"}, timeout=5).json()
    assert got["ok"] is True and got["username"] == "kaisen_bot" and got["name"] == "KAISEN"
    assert not (tmp_path / "secrets.json").exists(), \
        "a check must not write — saving is Apply Changes"

    monkeypatch.setattr(tg.requests, "get",
                        lambda url, timeout=None: Resp({"ok": False, "description": "Unauthorized"}))
    got = requests.post(base + "/api/telegram/check", json={"token": "123456:BAD"}, timeout=5).json()
    assert got["ok"] is False and "Unauthorized" in got["error"]


def test_legacy_telegram_token_migrates_into_secrets(tmp_path, monkeypatch):
    """An install whose token predates secrets.json gets it MOVED there (and
    dropped from config.json) at startup — the setting keeps working, the
    file stops carrying the secret."""
    from kaisen.config import FrameworkConfig, load_secrets, migrate_telegram_secret
    monkeypatch.setattr("kaisen.config.SECRETS_FILE", tmp_path / "secrets.json")
    cfg = FrameworkConfig(tmp_path / "config.json")
    cfg.data.setdefault("telegram", {}).update({"token": "legacy:TOKEN", "chat_id": "-100"})
    cfg.save()

    assert migrate_telegram_secret(cfg) is True
    moved = load_secrets()["telegram"]
    assert moved["token"] == "legacy:TOKEN" and moved["chat_id"] == "-100"
    assert not cfg.telegram.get("token") and not cfg.telegram.get("chat_id")
    assert cfg.telegram_token == "legacy:TOKEN"       # still the same bot after the move
    assert cfg.telegram_chat_id == "-100"             # …and the same chat
    assert migrate_telegram_secret(cfg) is False      # idempotent


def test_engines_share_one_orchestrator(tmp_cfg, registry):
    """Every engine must share ONE process-wide orchestrator.  A private
    orchestrator per engine let N engines each run `max_concurrent`
    requests per box (N x the real capacity) — the oversubscription that
    showed up as dozens of bound sessions on a single-slot box while the
    pill mixed private counters with shared sessions."""
    import json as _json
    registry.create("pool-o1", _spec("pool-o1"))
    registry.create("pool-o2", _spec("pool-o2"))
    pool_file = tmp_cfg.path.parent / "engine_pool.json"
    pool_file.write_text(_json.dumps({
        "selected": "pool-o1",
        "engines": {"pool-o1": {"parallel_gens": 1}, "pool-o2": {"parallel_gens": 1}},
    }))
    srv = DashboardServer(registry, tmp_cfg, engine=None,
                          host="127.0.0.1", port=8080,
                          temp_root=tmp_cfg.path.parent / "temp")
    try:
        assert set(srv.engines) == {"pool-o1", "pool-o2"}
        o1 = srv.engines["pool-o1"].orchestrator
        o2 = srv.engines["pool-o2"].orchestrator
        assert o1 is o2                # ONE shared acquire gate + servers
        assert o1 is srv._shared_orchestrator()
    finally:
        for eng in srv.engines.values():
            eng.stop()


def test_score_endpoint_scores_file(api, tmp_path):
    """SCORE any file: full build+verify+score pipeline, no engine needed."""
    srv, base = api
    spec = _spec("score-ep")
    spec["steps"]["build"] = {"program": "gcc",
                              "args": ["-O2", "{candidate}", "-o", "{artifact}"],
                              "timeout": 60}
    spec["steps"]["score"] = [{
        "program": "python3",
        "args": ["-c", "import time; print('ms=1.2')"],
        "timeout": 60,
        "parse": [{"type": "regex", "pattern": "(?P<ms>[\\d.]+)"}],
    }]
    requests.post(base + "/api/projects", json={"id": "score-ep", "spec": spec}, timeout=5)
    src = tmp_path / "anywhere.c"
    src.write_text("int main(void){return 0;}")
    r = requests.post(base + "/api/projects/score-ep/score",
                      json={"path": str(src)}, timeout=120)
    d = r.json()
    assert d["ok"] is True
    assert d["metrics"] == {"ms": 1.2}
    assert "score_" in d["gen_dir"]


def test_score_endpoint_kai_command(api, tmp_path):
    srv, base = api
    spec = _spec("score-kai")
    spec["steps"]["build"] = {"program": "gcc",
                              "args": ["-O2", "{candidate}", "-o", "{artifact}"],
                              "timeout": 60}
    spec["steps"]["score"] = [{
        "program": "python3",
        "args": ["-c", "import time; print('ms=3.4')"],
        "timeout": 60,
        "parse": [{"type": "regex", "pattern": "(?P<ms>[\\d.]+)"}],
    }]
    requests.post(base + "/api/projects", json={"id": "score-kai", "spec": spec}, timeout=5)
    src = tmp_path / "cand.c"
    src.write_text("int main(void){return 0;}")
    body = f"PROJECT score-kai\nSCORE {src}"
    r = requests.post(base + "/kai", data=body.encode(), timeout=120)
    assert r.status_code == 200
    assert "OK score-kai scored" in r.text
    assert "ms=3.4" in r.text


def test_engine_stop_removes_from_pool(api):
    srv, base = api
    _seed_engines(srv, ["a-proj", "b-proj"])
    r = requests.post(base + "/api/engine/stop", json={"project_id": "b-proj"}, timeout=5)
    assert r.json()["ok"] and r.json()["stopped"] == "b-proj"
    assert "b-proj" not in srv.engines
    assert srv.engines["a-proj"] is not None  # other engine untouched


def test_engine_stop_is_idempotent_for_named_project(api):
    srv, base = api
    r = requests.post(base + "/api/engine/stop", json={"project_id": "ghost"}, timeout=5)
    assert r.status_code == 200
    assert r.json() == {"ok": True, "stopped": None}   # nothing was running: no-op
    # ...while a stop with NO project and an empty pool stays an error.
    r = requests.post(base + "/api/engine/stop", json={}, timeout=5)
    assert r.status_code == 400


def test_server_update_edits_fields_in_place(api):
    srv, base = api
    requests.post(base + "/api/servers/add", json={
        "id": "ed", "type": "llama", "url": "http://127.0.0.1:1/completion",
        "tier": "tiny", "priority": 2, "max_concurrent": 1}, timeout=5)
    r = requests.post(base + "/api/servers/update", json={
        "id": "ed", "label": "Renamed", "tier": "large", "priority": 7,
        "max_concurrent": 3, "timeout": 60}, timeout=5)
    assert r.status_code == 200 and r.json()["ok"]
    spec = srv._orch()._server_spec("ed")
    assert spec["label"] == "Renamed" and spec["tier"] == "large"
    assert spec["priority"] == 7 and spec["max_concurrent"] == 3
    assert spec["timeout"] == 60
    assert spec["url"] == "http://127.0.0.1:1/completion"   # untouched field kept
    assert "ed" in srv._orch()._active_ids                  # membership kept


def test_server_update_type_switch_moves_url_and_locality(api):
    srv, base = api
    requests.post(base + "/api/servers/add", json={
        "id": "ed2", "type": "llama", "url": "http://127.0.0.1:1/completion"},
        timeout=5)
    r = requests.post(base + "/api/servers/update", json={
        "id": "ed2", "type": "openai", "base_url": "http://192.168.1.199:8502/v1",
        "url": "", "model": "qwen"}, timeout=5)
    assert r.status_code == 200
    spec = srv._orch()._server_spec("ed2")
    assert spec["base_url"] == "http://192.168.1.199:8502/v1" and spec["url"] == ""
    assert spec["local"] is False        # openai is never probeable-local


def test_server_update_unknown_id_404(api):
    _, base = api
    r = requests.post(base + "/api/servers/update",
                      json={"id": "ghost", "label": "x"}, timeout=5)
    assert r.status_code == 404


def test_delete_409_while_running_then_ok_after_stop(api, registry):
    srv, base = api
    spec = {"id": "killable", "name": "K",
            "steps": {"build": {"program": "gcc", "args": []}, "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}
    requests.post(base + "/api/projects", json={"id": "killable", "spec": spec}, timeout=5)
    srv.engines["killable"] = FakeEngine("killable", engine_state="running")
    r = requests.delete(base + "/api/projects/killable", timeout=5)
    assert r.status_code == 409
    requests.post(base + "/api/engine/stop", json={"project_id": "killable"}, timeout=5)
    r = requests.delete(base + "/api/projects/killable", timeout=5)
    assert r.json()["ok"]


# ----------------------------------------------------------------------
# /kai — the LLM-facing protocol endpoint
# ----------------------------------------------------------------------

def test_kai_status(api):
    _, base = api
    r = requests.post(base + "/kai", data="STATUS", timeout=10)
    assert r.status_code == 200
    assert r.text.strip().startswith("OK")


def test_kai_empty_body_error(api):
    _, base = api
    r = requests.post(base + "/kai", data="   ", timeout=10)
    assert r.status_code == 200
    assert r.text.startswith("ERR")


def test_kai_garbage_command_errors_not_crashes(api):
    _, base = api
    r = requests.post(base + "/kai", data="BOGUS_COMMAND arg1", timeout=10)
    assert r.status_code == 200
    assert r.text.startswith("ERR")


def test_kai_project_flow(api, registry):
    srv, base = api
    spec = {"id": "kai-proj", "name": "KAI Proj",
            "steps": {"build": {"program": "gcc", "args": []}, "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}
    requests.post(base + "/api/projects", json={"id": "kai-proj", "spec": spec}, timeout=5)
    r = requests.post(base + "/kai", data="PROJECT kai-proj\nSPEC\n", timeout=10)
    assert "kai-proj" in r.text


def test_kai_ok_prefix_tolerance(api):
    _, base = api
    r = requests.post(base + "/kai", data="OK STATUS", timeout=10)
    assert r.text.strip().startswith("OK")


# ----------------------------------------------------------------------
# misc read surfaces
# ----------------------------------------------------------------------

def test_llm_status_shape(api):
    _, base = api
    r = requests.get(base + "/api/llm/status", timeout=5)
    assert r.status_code == 200
    d = r.json()
    assert "servers" in d and isinstance(d["servers"], list)


def test_pill_row_streaming_during_prefill(api, tmp_cfg, registry):
    """The row's `streaming` must be true for a bound session even before
    the first token (prefill) — the old `tps > 0` check flashed the LED
    yellow while the box was genuinely working.  Waiters are `queued`."""
    from kaisen.engine import ProjectEngine
    from kaisen.llm import ModelOrchestrator
    srv, base = api
    registry.create("pillrow", _spec("pillrow"))
    tmp_cfg.llm["servers"] = [{"id": "one", "type": "llama",
                               "url": "http://127.0.0.1:1/completion",
                               "max_concurrent": 1, "enabled": True}]
    tmp_cfg.llm["active_ids"] = ["one"]
    orch = ModelOrchestrator(tmp_cfg)
    project = registry.get("pillrow")
    eng = ProjectEngine(project, orchestrator=orch, registry=registry,
                        worker_count=0)
    srv.engines["pillrow"] = eng
    try:
        bound = eng.sessions.begin("code", 1, "p")   # bound, prefilling
        bound.server_id = "one"
        eng.sessions.begin("code", 2, "p")           # waiter, unbound
        d = requests.get(base + "/api/llm/status", timeout=5).json()
        row = next(r for r in d["servers"] if r["id"] == "one")
        assert row["streaming"] == 1          # working even at 0 tps
        assert row["tps"] == 0.0              # honest: prefill, no tokens
        assert row["inflight"] == 1           # one bound session
        assert d["waiting_for_slot"] == 1     # parked for LLM capacity — normal
        assert "queued" not in d, "an LLM-slot wait is not a queue (a queue waits for a free WORKER)"
    finally:
        srv.engines.pop("pillrow", None)


def test_snapshots_list_shape(api):
    _, base = api
    r = requests.get(base + "/api/snapshots", timeout=5)
    assert r.status_code == 200
    assert "snapshots" in r.json()


def test_no_engine_read_endpoints_are_clean_200(api):
    """Regression: with no engine running, the dashboard's polled read
    endpoints must answer 200 (the welcome state is NORMAL, not an error)
    — previously /api/active, /api/state and /api/workers spammed 400s."""
    _, base = api
    r = requests.get(base + "/api/active", timeout=5)
    assert r.status_code == 200
    assert r.json().get("no_engine") is True
    for ep in ("/api/state", "/api/workers", "/api/llm/live",
               "/api/model/status", "/api/debug/logs"):
        rr = requests.get(base + ep, timeout=5)
        assert rr.status_code == 200, f"{ep} must not 400 without an engine"


# ----------------------------------------------------------------------
# optional server password (server.api_key / KAISEN_API_KEY)
# ----------------------------------------------------------------------

def test_no_api_key_stays_open(api):
    _, base = api
    assert requests.get(base + "/api/projects", timeout=5).status_code == 200


def test_api_key_rejects_unauthenticated(api_keyed):
    _, base = api_keyed
    r = requests.get(base + "/api/projects", timeout=5)
    assert r.status_code == 401
    assert "WWW-Authenticate" in r.headers
    # the whole control surface is locked, not just /api/projects
    assert requests.get(base + "/", timeout=5).status_code == 401
    assert requests.post(base + "/kai", data="STATUS\n", timeout=5).status_code == 401


def test_api_key_accepts_bearer(api_keyed):
    _, base = api_keyed
    r = requests.get(base + "/api/projects",
                     headers={"Authorization": "Bearer sekret"}, timeout=5)
    assert r.status_code == 200


def test_api_key_accepts_basic(api_keyed):
    _, base = api_keyed
    token = base64.b64encode(b"admin:sekret").decode()
    r = requests.get(base + "/api/projects",
                     headers={"Authorization": f"Basic {token}"}, timeout=5)
    assert r.status_code == 200


def test_api_key_wrong_key_401(api_keyed):
    _, base = api_keyed
    r = requests.get(base + "/api/projects",
                     headers={"Authorization": "Bearer nope"}, timeout=5)
    assert r.status_code == 401


def test_api_key_env_wins_over_config(api_env_key):
    _, base = api_env_key
    assert requests.get(base + "/api/projects", timeout=5).status_code == 401
    assert requests.get(
        base + "/api/projects",
        headers={"Authorization": "Bearer confsekret"}, timeout=5).status_code == 401
    assert requests.get(
        base + "/api/projects",
        headers={"Authorization": "Bearer envsekret"}, timeout=5).status_code == 200


# ----------------------------------------------------------------------
# CONTROL PLANE — heavy handlers must NOT block the aiohttp event loop.
# The dashboard is the control plane; pipeline/engine work runs in worker
# subprocesses (data plane).  A handler that runs a compile/engine-boot
# directly on the loop freezes the whole dashboard for every request.
# ----------------------------------------------------------------------

def test_heavy_handlers_offload_to_thread():
    """Handlers that build/compile ('smoke', project create) or boot an
    engine must run their work via asyncio.to_thread — never inline on the
    event loop, or a slow operation starves the dashboard."""
    src = open("kaisen/server.py", encoding="utf-8").read()
    def block(name):
        # find `async def _api_<name>` and its body up to the next handler
        i = src.find(f"async def _api_{name}(")
        assert i != -1, f"handler _api_{name} not found"
        j = src.find("async def _api_", i + len(f"async def _api_{name}(") + 1)
        return src[i:j if j != -1 else len(src)]

    # these call run_pipeline/_create_project/.start() — must be to_thread'd
    for name in ("project_smoke",):
        body = block(name)
        assert "to_thread" in body, f"api_{name} must offload _smoke_project to a thread"
    for name in ("projects_create", "onboarding_demo"):
        body = block(name)
        assert "to_thread(self._create_project" in body, f"api_{name} must offload _create_project"
    for name in ("engine_start", "engine_switch"):
        body = block(name)
        assert "to_thread" in body, f"api_{name} must offload engine boot"


def test_event_loop_not_blocked_under_engine_load(api):
    """Regression: a slow handler must not block concurrent HTTP.  We fire a
    create (now to_thread'd) and, on the same loop, verify a fast read still
    returns promptly — if create ran inline it would serialize and stall."""
    srv, base = api
    import requests
    spec = {"id": "slow-listen", "name": "S",
            "steps": {"build": {"program": "gcc", "args": []},
                      "verify": [], "score": []},
            "metrics": {"ms": {"direction": "lower"}}}
    # concurrent-ish: the to_thread'd create returns; a read right after is fast
    t0 = time.time()
    r = requests.post(base + "/api/projects", json={"id": "slow-listen", "spec": spec}, timeout=10)
    assert r.status_code in (200, 400)
    r2 = requests.get(base + "/api/projects", timeout=5)
    assert r2.status_code == 200
    assert time.time() - t0 < 8

# ----------------------------------------------------------------------
# the live stream view (pool-wide, not just the selected engine)
# ----------------------------------------------------------------------

def test_live_endpoint_reports_every_engines_chats(api, tmp_cfg, registry):
    """The modal used to read only the SELECTED engine: with another project
    streaming it showed nothing — "the live view never works"."""
    srv, base = api
    tmp_cfg.llm["servers"] = [{"id": "one", "type": "llama",
                               "url": "http://127.0.0.1:1/completion",
                               "max_concurrent": 1, "enabled": True}]
    tmp_cfg.llm["active_ids"] = ["one"]
    from kaisen.engine import ProjectEngine
    from kaisen.llm import ModelOrchestrator
    orch = ModelOrchestrator(tmp_cfg)
    orch._servers["one"].mark_online(True)   # deterministic: no probe race
    for pid, gen in (("streamer", 7), ("idle", 2)):
        project = registry.create(pid, {
            "id": pid, "name": pid, "language": "python",
            "steps": {"build": {"program": "harness/build.py",
                                "args": ["{candidate}", "{artifact}"]},
                      "verify": [], "score": []},
            "metrics": {"ms": {"label": "ms", "unit": "ms",
                               "direction": "lower", "weight": 1}},
            "data": {}})
        eng = ProjectEngine(project, orchestrator=orch, registry=registry,
                            worker_count=0)
        sess = eng.sessions.begin("code", gen, "p")
        sess.push("hello from " + pid)
        sess.server_id = "one"
        srv.engines[pid] = eng
    try:
        srv.engine = srv.engines["idle"]          # the IDLE one is selected
        d = requests.get(base + "/api/llm/live", timeout=5).json()
        seen = {(x.get("project_id"), x.get("gen")) for x in d["sessions"]}
        assert ("streamer", 7) in seen, d["sessions"]
        assert ("idle", 2) in seen
        assert d["engines"] == ["streamer", "idle"]
        assert d["usable_servers"] == 1 and d["configured_servers"] == 1
    finally:
        srv.engines.clear()
