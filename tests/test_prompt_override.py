# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
"""Per-project generation_boost overrides the built-in full-program tail."""
from __future__ import annotations

from pathlib import Path

from kaisen.engine import ProjectEngine
from kaisen.llm import ModelOrchestrator
from kaisen.projects import ProjectRegistry


def _project(tmp_path: Path, prompts: dict):
    reg = ProjectRegistry(tmp_path / "projects")
    spec = {
        "id": "prompt-proj",
        "name": "Prompt Project",
        "language": "cpp",
        "prompts": {"goal": "Make it smaller.", **prompts},
        "data": {"contract_text": "CONTRACT TEXT", "code_char_limit": 60000},
        "steps": {
            "build": {"program": "true"},
            "verify": [],
            "score": [],
        },
        "metrics": {"x": {"direction": "lower", "weight": 1.0}},
    }
    p = reg.create("prompt-proj", spec)
    return reg, p


def test_generation_boost_override_replaces_builtin_tail(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path, {
        "generation_boost": "Return ONLY a ```{{lang_fence}} unified diff. NO COMPLETE PROGRAM.",
    })
    eng = ProjectEngine(p, orchestrator=ModelOrchestrator(tmp_cfg), registry=reg)
    prompt = eng._build_prompt(1, "int main(){}", p.best_dir / "program.cpp")
    assert "Return ONLY a ```cpp unified diff. NO COMPLETE PROGRAM." in prompt
    assert "COMPLETE improved" not in prompt
    assert "Make it smaller." in prompt


def test_default_generation_boost_still_used_without_override(tmp_path, tmp_cfg):
    reg, p = _project(tmp_path, {})
    eng = ProjectEngine(p, orchestrator=ModelOrchestrator(tmp_cfg), registry=reg)
    prompt = eng._build_prompt(1, "int main(){}", p.best_dir / "program.cpp")
    assert "COMPLETE" in prompt
