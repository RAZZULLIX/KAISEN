# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
"""Durable pending-job journal: untested candidates survive a crash/restart."""
from __future__ import annotations

from pathlib import Path

from kaisen.engine import ProjectEngine, STATE_RUNNING
from kaisen.llm import ModelOrchestrator
from kaisen.projects import ProjectRegistry
from kaisen.util import load_json


class _FakePool:
    def __init__(self):
        self.submitted = []
        self.unregistered = []
        self.registered = []

    def submit(self, job):
        self.submitted.append(job)

    def register(self, *args, **kwargs):
        self.registered.append((args, kwargs))

    def unregister(self, project_id):
        self.unregistered.append(project_id)

    def start(self, n):
        return n


def _project(tmp_path: Path):
    reg = ProjectRegistry(tmp_path / "projects")
    spec = {
        "id": "pending-proj",
        "name": "Pending Project",
        "language": "python",
        "steps": {
            "build": {"program": "true"},
            "verify": [],
            "score": [],
        },
        "metrics": {"x": {"direction": "lower", "weight": 1.0}},
        "data": {"baseline_source": "baseline.py"},
    }
    p = reg.create("pending-proj", spec)
    (p.path / "baseline.py").write_text("print(0)\n", encoding="utf-8")
    return reg, p


def _engine(project, registry, tmp_cfg):
    eng = ProjectEngine(project, orchestrator=ModelOrchestrator(tmp_cfg),
                        registry=registry, worker_count=0)
    eng.pool = _FakePool()
    return eng


def test_submit_journals_and_restore_requeues_untested(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path)
    eng = _engine(p, reg, tmp_cfg)
    gen_dir = p.runs_dir / "gen_000007"
    gen_dir.mkdir(parents=True)
    cand = gen_dir / "candidate.py"
    cand.write_text("print('seven')\n", encoding="utf-8")

    eng._submit(7, str(cand), gen_dir, gen_time=1.25)
    assert len(eng.pool.submitted) == 1
    assert eng.pool.submitted[0]["generation"] == 7
    journal = load_json(p.path / "pending_jobs.json", {})
    assert len(journal) == 1
    assert next(iter(journal.values()))["candidate"] == str(cand)

    # A fresh engine (simulating server restart) re-submits the untested job.
    eng2 = _engine(p, reg, tmp_cfg)
    assert eng2._restore_pending_jobs() == 1
    assert len(eng2.pool.submitted) == 1
    assert eng2.pool.submitted[0]["job_id"] == eng.pool.submitted[0]["job_id"]
    assert 7 in eng2._in_flight
    # Restoring again in the same process is idempotent.
    assert eng2._restore_pending_jobs() == 0
    assert len(eng2.pool.submitted) == 1


def test_completed_generation_is_pruned_not_rerun(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path)
    eng = _engine(p, reg, tmp_cfg)
    gen_dir = p.runs_dir / "gen_000008"
    gen_dir.mkdir(parents=True)
    cand = gen_dir / "candidate.py"
    cand.write_text("print('eight')\n", encoding="utf-8")
    eng._submit(8, str(cand), gen_dir)
    # The result was written before the crash, but the journal entry survived.
    eng.results.append({"generation": 8, "outcome": "ok"})

    eng2 = _engine(p, reg, tmp_cfg)
    assert eng2._restore_pending_jobs() == 0
    assert eng2.pool.submitted == []
    assert load_json(p.path / "pending_jobs.json", {}) == {}


def test_explicit_stop_clears_pending_journal(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path)
    eng = _engine(p, reg, tmp_cfg)
    gen_dir = p.runs_dir / "gen_000009"
    gen_dir.mkdir(parents=True)
    cand = gen_dir / "candidate.py"
    cand.write_text("print('nine')\n", encoding="utf-8")
    eng._submit(9, str(cand), gen_dir)
    eng._set_state(STATE_RUNNING)
    eng.stop()
    assert load_json(p.path / "pending_jobs.json", {}) == {}
    assert eng._in_flight == {}


def test_untested_run_dir_recovered_without_journal(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path)
    gen_dir = p.runs_dir / "gen_000011"
    gen_dir.mkdir(parents=True)
    cand = gen_dir / "candidate.py"
    cand.write_text("print('eleven')\n", encoding="utf-8")

    eng = _engine(p, reg, tmp_cfg)
    assert eng._restore_pending_jobs() == 1
    assert len(eng.pool.submitted) == 1
    assert eng.pool.submitted[0]["generation"] == 11
    assert 11 in eng._in_flight
    journal = load_json(p.path / "pending_jobs.json", {})
    assert len(journal) == 1


def test_missing_candidate_is_dropped_from_journal(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path)
    eng = _engine(p, reg, tmp_cfg)
    gen_dir = p.runs_dir / "gen_000010"
    gen_dir.mkdir(parents=True)
    cand = gen_dir / "candidate.py"
    cand.write_text("print('ten')\n", encoding="utf-8")
    eng._submit(10, str(cand), gen_dir)
    cand.unlink()

    eng2 = _engine(p, reg, tmp_cfg)
    assert eng2._restore_pending_jobs() == 0
    assert load_json(p.path / "pending_jobs.json", {}) == {}
