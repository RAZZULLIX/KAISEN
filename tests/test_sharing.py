# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
"""Tests for hashtag candidate sharing (same hashtag + same code identity)."""
from __future__ import annotations

import json
from pathlib import Path

from kaisen.engine import ProjectEngine, STATE_JOINING, STATE_RUNNING
from kaisen.llm import ModelOrchestrator
from kaisen.projects import Project, ProjectRegistry, normalize_hashtags, validate_spec
from kaisen.sharing import SharedGenerationPool


class _P:
    def __init__(self, pid, hashtags, identity):
        self.id = pid
        self.hashtags = hashtags
        self.code_identity = identity


def test_pool_shares_only_matching_hashtag_and_code_identity():
    pool = SharedGenerationPool()
    source = _P("a", ["fast-main"], "id-1")
    same = _P("b", ["fast-main", "other"], "id-1")
    other = _P("c", ["fast-main"], "id-2")
    no_tag = _P("d", ["unrelated"], "id-1")
    assert pool.publish(source, 7, "int main(){}", {"bytes": 10}, "ok")
    # Same code identity + common hashtag: visible, and the code is untouched.
    got = pool.take(same)
    assert got and got["code"] == "int main(){}"
    assert got["source_project"] == "a" and got["source_generation"] == 7
    assert got["hashtags"] == ["fast-main"]
    # Different code identity or no common hashtag: never shared.
    assert pool.take(other) is None
    assert pool.take(no_tag) is None
    # Once a receiver has seen the hash, it does not get it again.
    assert pool.take(same, seen_hashes=[got["sha"]]) is None
    # Publishing the same code under another hashtag merges tags, no dup code.
    assert pool.publish(_P("e", ["fast-extra"], "id-1"), 8, "int main(){}")
    assert len(pool.snapshot()) == 1
    assert "fast-extra" in pool.snapshot()[0]["hashtags"]
    # A receiver with the new hashtag can take it.
    assert pool.take(_P("f", ["fast-extra"], "id-1"))["sha"] == got["sha"]


def test_hashtags_normalize_and_validate():
    assert normalize_hashtags(["#Fast-Main", " fast-main ", "", "#x_y"]) == [
        "fast-main", "x_y"]
    assert normalize_hashtags("not-a-list") == "not-a-list"
    spec = {
        "id": "p", "name": "P", "steps": {"build": {"program": "x"}},
        "metrics": {"x": {"direction": "lower", "weight": 1.0}},
        "hashtags": ["#Fast_Main", "fast-main"],
    }
    assert validate_spec(spec) == []
    bad = dict(spec, hashtags=["bad tag"])
    assert any("hashtags:" in e for e in validate_spec(bad))


def test_project_code_identity_uses_baseline_and_build(tmp_path: Path):
    def make(pid, baseline_text, build_text):
        root = tmp_path / pid
        (root / "harness").mkdir(parents=True)
        (root / "baseline.cpp").write_text(baseline_text)
        (root / "harness" / "build.py").write_text(build_text)
        (root / "project.json").write_text(json.dumps({
            "id": pid, "name": pid,
            "language": "cpp",
            "hashtags": ["#Fast-Main"],
            "steps": {"build": {"program": "harness/build.py"}},
            "data": {"baseline_source": "baseline.cpp"},
        }))
        return Project(root)

    a = make("a", "same code", "same build")
    b = make("b", "same code", "same build")
    c = make("c", "different code", "same build")
    d = make("d", "same code", "different build")
    assert a.hashtags == ["fast-main"]
    assert a.code_identity == b.code_identity
    assert a.code_identity != c.code_identity
    assert a.code_identity != d.code_identity
    reg = ProjectRegistry(tmp_path)
    rows = {r["id"]: r for r in reg.list()}
    assert rows["a"]["hashtags"] == ["fast-main"]
    assert "code_identity" not in rows["a"]  # kept out of the 2s poll payload
    assert a.code_identity is not None


def _sharing_project(registry: ProjectRegistry, pid: str, baseline: str = "x") -> Project:
    spec = {
        "id": pid, "name": pid, "language": "python",
        "hashtags": ["fast-main"],
        "steps": {"build": {"program": "harness/build.py"},
                  "verify": [], "score": []},
        "metrics": {"x": {"direction": "lower", "weight": 1.0}},
        "data": {"baseline_source": "baseline.py"},
    }
    p = registry.create(pid, spec)
    (p.path / "harness").mkdir(exist_ok=True)
    (p.path / "harness" / "build.py").write_text("build\n")
    (p.path / "baseline.py").write_text(baseline)
    return p


def test_engine_publishes_and_consumes_shared_candidate(tmp_cfg, registry, tmp_path):
    a = _sharing_project(registry, "a")
    b = _sharing_project(registry, "b")
    c = _sharing_project(registry, "c", baseline="different")
    eng_a = ProjectEngine(a, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    eng_b = ProjectEngine(b, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    eng_c = ProjectEngine(c, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    cand_dir = tmp_path / "cand"
    cand_dir.mkdir()
    cand = cand_dir / "candidate.py"
    cand.write_text("print(1)\n")
    eng_a._publish_shared(1, {"candidate": str(cand), "gen_dir": str(cand_dir)},
                          {"metrics": {"x": 1}, "outcome": "ok"})
    taken = eng_b._take_shared_candidate()
    assert taken and taken["code"] == "print(1)\n"
    assert taken["source_project"] == "a"
    assert eng_b._take_shared_candidate() is None  # consumed once per project
    assert eng_c._take_shared_candidate() is None  # different code identity


def test_backfill_shares_constraint_violated_and_failures_dedupes(tmp_cfg, registry):
    a = _sharing_project(registry, "a")
    b = _sharing_project(registry, "b")
    eng_a = ProjectEngine(a, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    eng_b = ProjectEngine(b, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)

    def add(eng, gen, code, outcome):
        d = eng.project.runs_dir / f"gen_{gen:06d}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "candidate.py").write_text(code, encoding="utf-8")
        eng.state.append_history({"generation": gen, "outcome": outcome,
                                  "detail": "historical"})
        eng.state.save()

    add(eng_a, 1, "print('valid')\n", "valid")
    add(eng_a, 2, "print('constraint')\n", "constraint_violated")
    add(eng_a, 3, "print('broken')\n", "build_fail")
    add(eng_a, 4, "print('scope')\n", "scope_violation")
    assert eng_a.backfill_shared_candidates() == 3

    # B inherits the build failure without a worker run, then evaluates the
    # constraint-violated candidate under its own pipeline.
    taken = eng_b._take_shared_candidate()
    assert taken and taken["code"] == "print('constraint')\n"
    assert any(h.get("outcome") == "build_fail" and h.get("shared_from")
               for h in eng_b.state.history)
    assert not any(h.get("outcome") == "scope_violation" and h.get("shared_from")
                   for h in eng_b.state.history)

    # Same semantic code in B's own history is not retested from the pool.
    add(eng_b, 5, "# same KAISEN semantic code\nprint('valid')\n", "valid")
    eng_b.backfill_shared_candidates(remove_existing=True)
    rest = []
    while True:
        x = eng_b._take_shared_candidate()
        if x is None:
            break
        rest.append(x["code"])
    assert "print('valid')\n" not in rest

    # Same semantic code = one shared generation: re-publishing with extra
    # comments does not create a second pool entry or a new generation.
    from kaisen import skills as sk
    pool = eng_a.shared_pool
    before = len(pool.snapshot())
    sh = sk.semantic_hash("print('valid')\n", "python")
    sh_comment = sk.semantic_hash("# comment\nprint('valid')\n", "python")
    assert sh == sh_comment
    gen_before = pool.generation_for(a.code_identity, sh)
    pool.publish(a, 99, "# comment\nprint('valid')\n", outcome="valid",
                 sha=sh_comment)
    assert len(pool.snapshot()) == before
    assert pool.generation_for(a.code_identity, sh_comment) == gen_before


def test_shared_pool_persists_entries_and_backfill_marks(tmp_path):
    path = tmp_path / ".shared_pool.json"
    pool = SharedGenerationPool(path=path)
    src = _P("a", ["fast-main"], "id-1")
    assert pool.publish(src, 7, "print('x')\n", {"x": 1}, "build_fail")
    pool.mark_backfilled(src)
    assert pool.backfill_matches(src)

    loaded = SharedGenerationPool(path=path)
    assert loaded.backfill_matches(src)
    assert len(loaded.snapshot()) == 1
    got = loaded.take(_P("b", ["fast-main"], "id-1"))
    assert got and got["code"] == "print('x')\n"
    assert got["source_generation"] == 7
    assert loaded.generation_for("id-1", got["sha"]) == 7
    loaded.remove_project("a")
    assert not loaded.backfill_matches(src)
    assert SharedGenerationPool(path=path).snapshot() == []


def test_restart_skips_backfill_and_does_not_rejoin_seen_failure(tmp_cfg, registry):
    a = _sharing_project(registry, "a")
    b = _sharing_project(registry, "b")
    eng_a = ProjectEngine(a, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    eng_b = ProjectEngine(b, orchestrator=ModelOrchestrator(tmp_cfg), registry=registry, worker_count=0)
    d = a.runs_dir / "gen_000001"
    d.mkdir(parents=True, exist_ok=True)
    (d / "candidate.py").write_text("print('broken')\n", encoding="utf-8")
    eng_a.state.append_history({"generation": 1, "outcome": "build_fail", "detail": "historical"})
    eng_a.state.save()
    assert eng_a.backfill_shared_candidates() == 1
    assert eng_a.backfill_shared_candidates() == 0  # persisted mark: no rejoin

    # A fresh registry (server restart) loads the pool + mark and skips again.
    restarted = ProjectRegistry(registry.root)
    a2 = restarted.get("a")
    eng_a2 = ProjectEngine(a2, orchestrator=ModelOrchestrator(tmp_cfg), registry=restarted, worker_count=0)
    eng_a2._state = STATE_RUNNING
    assert eng_a2.backfill_shared_candidates() == 0
    assert eng_a2.engine_state == STATE_RUNNING  # never entered JOINING

    reg_b = ProjectRegistry(registry.root)
    b2 = reg_b.get("b")
    eng_b2 = ProjectEngine(b2, orchestrator=ModelOrchestrator(tmp_cfg), registry=reg_b, worker_count=0)
    snap = reg_b.shared_pool.snapshot()
    assert len(snap) == 1
    failure_sha = snap[0]["sha"]
    # A shared failure is inherited (not returned as code) and never re-run.
    assert eng_b2._take_shared_candidate() is None
    assert any(h.get("shared_from") for h in eng_b2.state.history)
    # Simulate an older/lost seen_hashes: history provenance still reserves
    # the shared failure hash during backfill, so it is never re-inherited.
    (b.path / "seen_hashes.json").unlink(missing_ok=True)
    eng_b2.backfill_shared_candidates(remove_existing=True)
    seen = set(json.loads((b.path / "seen_hashes.json").read_text()))
    assert failure_sha in seen
    assert eng_b2._take_shared_candidate() is None
    assert sum(1 for h in eng_b2.state.history if h.get("shared_from")) == 1


def test_backfill_shows_joining_only_during_dedupe(tmp_cfg, registry):
    a = _sharing_project(registry, "a")
    eng = ProjectEngine(a, orchestrator=ModelOrchestrator(tmp_cfg),
                        registry=registry, worker_count=0)
    eng._state = STATE_RUNNING
    seen = []

    def fake_impl(remove_existing=False):
        seen.append(eng.engine_state)
        return 0

    eng._backfill_shared_candidates_impl = fake_impl
    assert eng.backfill_shared_candidates() == 0
    assert seen == [STATE_JOINING]
    assert eng.engine_state == STATE_RUNNING
