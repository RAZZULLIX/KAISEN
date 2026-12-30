# Copyright (c) 2026 LABORATORI RAZZULLIX SRL <https://laboratorirazzullix.it>
# SPDX-License-Identifier: MIT
# Licensed under the MIT License; see LICENSE.
"""Project specs and registry.

A project is a directory under projects/<id>/ containing:
  project.json   — the declarative spec (pipeline steps, metrics, guardrails,
                   prompts, skills, data)
  harness/       — the harness programs (user-authored; the "programs" the
                   pipeline runs, in the order the spec declares)
  prompts/       — modular generation/study/lesson prompt templates
  runs/          — per-generation artifacts (created at runtime)
  best/          — champion artifacts (created at runtime)
  state.json     — runtime state (created at runtime)

Pipeline command placeholders (substituted per step):
  {candidate}   path to the candidate source file
  {artifact}    path to the built artifact (after the build step)
  {project_dir} the project directory
  {workdir}     scratch dir for this generation (owned by the worker)
"""

from __future__ import annotations

import copy
import hashlib
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import PROJECTS_DIR
from .scores import validate_metric_schema
from .goals import validate_goal
from .sharing import SharedGenerationPool
from .util import load_json, save_json

SPEC_FILE = "project.json"
HARNESS_DIR = "harness"
PROMPTS_DIR = "prompts"
RUNS_DIR = "runs"
BEST_DIR = "best"
STATE_FILE = "state.json"

# Steps that take a list of commands (order matters).
MULTI_STEPS = ("verify", "score")
SINGLE_STEPS = ("build",)

DEFAULT_SPEC: Dict[str, Any] = {
    "id": "",
    "name": "",
    "description": "",
    "tags": [],
    # Opt-in candidate-sharing groups (e.g. ["fast-main"]).  Projects with a
    # common hashtag AND the same code identity share generated code; goals,
    # prompts and scoring stay per-project.
    "hashtags": [],
    "language": "c",
    "artifact_name": "program",
    "steps": {
        "build": {
            "program": "harness/build.py",
            "args": ["{candidate}", "{artifact}"],
            "timeout": 120,
            "memory_limit_mb": 4096,
        },
        "verify": [],
        "score": [],
    },
    "metrics": {},
    # Success criterion + what to do when it is met.  `when` absent/None ==
    # the project has no goal; `then` empty/absent == the default actions
    # (stop the project, ping).
    "goal": {"when": None, "then": []},
    "telemetry": {"enabled": True, "progress_token": "KAISEN_PROGRESS", "live_fields": []},
    # Startup sizing: project > config defaults > built-in 1/1.
    "engine": {"workers": None, "parallel_gens": None,
               "max_parallel": None, "reserve": False,
               "max_workers": None, "reserve_workers": None},
    "select": {"hysteresis": 1.0001},
    "guardrails": {"enabled": True, "allow_extra": [], "deny_extra": []},
    "prompts": {"generation_dir": "prompts/generation", "study": "", "lesson": ""},
    "skills": {"analyze": True, "dedup": True, "deepwork": {"enabled": False}},
    "data": {},
}


_HASHTAG_RE = re.compile(r"^[a-z0-9_-]+$")


def normalize_hashtag(value: Any) -> str:
    """Canonical hashtag: lower-case, no leading '#'."""
    return str(value or "").strip().lstrip("#").strip().lower()


def normalize_hashtags(values: Any) -> Any:
    """Normalize a hashtag list; non-lists are returned unchanged so
    validate_spec can report the structural error."""
    if values is None:
        return []
    if not isinstance(values, list):
        return values
    out: List[str] = []
    for value in values:
        if not isinstance(value, str):
            out.append(value)
            continue
        tag = normalize_hashtag(value)
        if tag and tag not in out:
            out.append(tag)
    return out


def validate_spec(spec: Dict[str, Any]) -> List[str]:
    """Structural validation of a project spec. Returns a list of errors
    (empty == valid)."""
    errors: List[str] = []
    if not spec.get("id"):
        errors.append("id: required")
    if not spec.get("name"):
        errors.append("name: required")
    tags = spec.get("tags")
    if tags is not None:
        if not isinstance(tags, list):
            errors.append("tags: must be a list of set ids")
        else:
            for t in tags:
                if not isinstance(t, str) or not re.fullmatch(r"[a-z0-9_-]+", t):
                    errors.append(f"tags: ids must match [a-z0-9_-]+ (got {t!r})")
    hashtags = spec.get("hashtags")
    if hashtags is not None:
        if not isinstance(hashtags, list):
            errors.append("hashtags: must be a list of tags (e.g. [\"#fast-main\"])")
        else:
            for tag in hashtags:
                if not isinstance(tag, str) or not _HASHTAG_RE.fullmatch(normalize_hashtag(tag)):
                    errors.append(f"hashtags: tags must match [a-z0-9_-]+ (optional leading #; got {tag!r})")
    steps = spec.get("steps") or {}
    if "build" not in steps:
        errors.append("steps.build: required")
    for stage in ("verify", "score"):
        for i, step in enumerate(steps.get(stage, []) or []):
            if not isinstance(step, dict):
                errors.append(f"steps.{stage}[{i}]: must be an object")
                continue
            inline = step.get("inline")
            has_inline = isinstance(inline, dict) and str(inline.get("code", "")).strip()
            if not step.get("program") and not has_inline:
                errors.append(f"steps.{stage}[{i}]: program or inline script required")
            if stage == "score":
                stg = step.get("stage")
                if stg is not None and stg not in ("screen", "confirm"):
                    errors.append(f"steps.score[{i}].stage: must be 'screen' or 'confirm' (screen = cheap filter, confirm = robust measurement used for selection)")
    metrics = spec.get("metrics") or {}
    # validate_metric_schema reports the empty case — don't double it.
    errors.extend(validate_metric_schema(metrics))
    errors.extend(validate_goal(spec.get("goal"), metrics))
    eng = spec.get("engine") or {}
    autofix = eng.get("autofix")
    if autofix is not None:
        if not isinstance(autofix, dict):
            errors.append("engine.autofix: must be an object")
        else:
            tries = autofix.get("tries")
            repair = autofix.get("repair")
            if tries is not None:
                try:
                    if int(tries) < 1:
                        errors.append("engine.autofix.tries: must be an integer >= 1")
                except (TypeError, ValueError):
                    errors.append("engine.autofix.tries: must be an integer >= 1")
            if repair is not None:
                try:
                    if int(repair) < 0:
                        errors.append("engine.autofix.repair: must be an integer >= 0 (0 = LLM repair off)")
                except (TypeError, ValueError):
                    errors.append("engine.autofix.repair: must be an integer >= 0 (0 = LLM repair off)")
    bc = eng.get("build_cache")
    if bc is not None and not isinstance(bc, bool):
        errors.append("engine.build_cache: must be boolean")
    retention = eng.get("retention")
    if retention is not None:
        if not isinstance(retention, dict):
            errors.append("engine.retention: must be an object")
        else:
            kl = retention.get("keep_last")
            if kl is not None and (not isinstance(kl, int) or isinstance(kl, bool) or kl < 1):
                errors.append("engine.retention.keep_last: must be an integer >= 1")
            kb = retention.get("keep_best")
            if kb is not None and not isinstance(kb, bool):
                errors.append("engine.retention.keep_best: must be boolean")
            en = retention.get("enabled")
            if en is not None and not isinstance(en, bool):
                errors.append("engine.retention.enabled: must be boolean")
    telemetry = spec.get("telemetry") or {}
    if not isinstance(telemetry.get("live_fields", []), list):
        errors.append("telemetry.live_fields: must be a list of metric keys shown live in worker cards")
    for key in telemetry.get("live_fields", []):
        if not isinstance(key, str) or not key:
            errors.append("telemetry.live_fields: keys must be non-empty strings")
        # Every metric must come from a score step's parse rules or be
        # declared as a derived/baseline metric — warn, not error, since
        # parse rules may be added later.
        pass
    try:
        hyst = float((spec.get("select") or {}).get("hysteresis", 1.0001))
        if hyst < 1.0:
            errors.append("select.hysteresis: must be >= 1 (values below 1 accept worse results as improvements)")
    except (TypeError, ValueError):
        errors.append("select.hysteresis: must be numeric")
    return errors


def _merge_defaults(spec: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(DEFAULT_SPEC)
    merged.update(copy.deepcopy(spec))
    # nested merges
    for section in ("steps", "metrics", "goal", "telemetry", "engine", "select", "guardrails", "prompts", "skills", "data"):
        if isinstance(spec.get(section), dict):
            base = merged.get(section)
            if isinstance(base, dict):
                base.update(copy.deepcopy(spec[section]))
    merged["hashtags"] = normalize_hashtags(merged.get("hashtags", []))
    return merged


class Project:
    def __init__(self, path: Path):
        self.path = path
        self.spec: Dict[str, Any] = _merge_defaults(load_json(path / SPEC_FILE, {}))
        self.spec["dir"] = str(path)
        self._identity_cache: Optional[str] = None

    def reload(self) -> None:
        """Re-read project.json into this Project (spec changes apply to the
        engine/workers at the next generation without a restart)."""
        self.spec = _merge_defaults(load_json(self.path / SPEC_FILE, {}))
        self.spec["dir"] = str(self.path)
        self._identity_cache = None

    @property
    def id(self) -> str:
        return self.spec.get("id", self.path.name)

    @property
    def hashtags(self) -> List[str]:
        return list(normalize_hashtags(self.spec.get("hashtags") or []))

    @property
    def code_identity(self) -> Optional[str]:
        """Stable identity of the code this project edits.

        Explicit `data.code_identity` wins.  Otherwise hash the baseline
        source plus the build script (target file + harness); two projects
        with the same identity are safe drop-in recipients for each other's
        candidates.  No baseline/build => no sharing (None).
        """
        if self._identity_cache is not None:
            return self._identity_cache
        data = self.spec.get("data") or {}
        explicit = data.get("code_identity")
        if explicit:
            self._identity_cache = str(explicit)
            return self._identity_cache
        baseline = data.get("baseline_source")
        if not baseline:
            return None
        src = Path(baseline)
        if not src.is_absolute():
            src = self.path / src
        if not src.is_file():
            return None
        h = hashlib.sha256()
        try:
            h.update(src.read_bytes())
        except OSError:
            return None
        build = ((self.spec.get("steps") or {}).get("build") or {})
        program = str(build.get("program") or "")
        if program:
            prog = Path(program)
            if not prog.is_absolute():
                prog = self.path / prog
            if prog.is_file():
                try:
                    h.update(prog.read_bytes())
                except OSError:
                    pass
        h.update(str(self.spec.get("language") or "").encode("utf-8"))
        self._identity_cache = h.hexdigest()[:24]
        return self._identity_cache

    @property
    def name(self) -> str:
        return self.spec.get("name", self.id)

    @property
    def harness_dir(self) -> Path:
        return self.path / HARNESS_DIR

    @property
    def prompts_dir(self) -> Path:
        return self.path / PROMPTS_DIR

    @property
    def runs_dir(self) -> Path:
        return self.path / RUNS_DIR

    @property
    def best_dir(self) -> Path:
        return self.path / BEST_DIR

    @property
    def state_file(self) -> Path:
        return self.path / STATE_FILE
    def resolve_program(self, program: str) -> Path:
        """Resolve a step's program path relative to the project dir.
        Bare system launchers (gcc, python3, make, …) stay as-is — they
        are the guardrail allowlist, not project files."""
        from .guardrails import ALLOWED_LAUNCHERS
        p = Path(program)
        if p.is_absolute():
            return p
        if program in ALLOWED_LAUNCHERS and "/" not in program:
            return p
        return (self.path / p).resolve()

    def ensure_dirs(self) -> None:
        for d in (self.harness_dir, self.prompts_dir, self.runs_dir, self.best_dir):
            d.mkdir(parents=True, exist_ok=True)

    @property
    def default_workers(self) -> int:
        """Startup sizing priority: project spec > config defaults > 1."""
        from .config import get_config
        spec_n = (self.spec.get("engine") or {}).get("workers")
        if spec_n:
            return max(1, int(spec_n))
        cfg_n = get_config().workers.get("default_count")
        if cfg_n:
            return max(1, int(cfg_n))
        return 1

    @property
    def default_parallel_gens(self) -> int:
        """Startup sizing priority: project spec > config defaults > 1.

        `0` / `"auto"` means AUTO: use the total configured LLM slot
        capacity so all available slots are shared evenly across projects.
        """
        from .config import get_config
        spec_n = (self.spec.get("engine") or {}).get("parallel_gens")
        if spec_n in (0, "0", "auto", "AUTO"):
            return 0
        if spec_n:
            return max(1, int(spec_n))
        cfg_n = get_config().engine.get("default_parallel_gens")
        if cfg_n in (0, "0", "auto", "AUTO"):
            return 0
        if cfg_n:
            return max(1, int(cfg_n))
        return 1

    @property
    def max_parallel(self) -> int | None:
        """OPTIONAL spend cap: the most generations of THIS project that may
        be in flight at once.  None (default) = no cap — the project shares
        the pool with every other project, one generation per turn."""
        n = (self.spec.get("engine") or {}).get("max_parallel")
        if n in (None, "", 0, "0"):
            return None
        return max(1, int(n))

    @property
    def max_workers(self) -> int | None:
        """OPTIONAL spend cap on the SHARED worker pool: the most jobs this
        project may have outstanding (queued + running) at once.  None
        (default) = no cap — its jobs share the whole pool, one per turn."""
        n = (self.spec.get("engine") or {}).get("max_workers")
        if n in (None, "", 0, "0"):
            return None
        return max(1, int(n))

    @property
    def reserve_workers(self) -> int | None:
        """OPTIONAL guaranteed worker slots: this project is served up to
        this many concurrent jobs without waiting for its turn in the
        rotation.  None (default) = no reservation, the pool is shared."""
        n = (self.spec.get("engine") or {}).get("reserve_workers")
        if n in (None, "", 0, "0"):
            return None
        return max(1, int(n))

    @property
    def reserve(self) -> bool:
        """OPTIONAL reservation: when true this project HOLDS its endpoint
        slots across generations so its pipelines always have a server.
        Default false — slots are never reserved, the pool is always
        shared (one generation per project turn)."""
        return bool((self.spec.get("engine") or {}).get("reserve"))


class ProjectRegistry:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else PROJECTS_DIR
        self._projects: Dict[str, Project] = {}
        # Persist shared hashtag generations + completed-backfill marks so
        # restarting KAISEN does not rescan/republish/rejoin the same
        # historical candidates for every hashtag group.
        self.shared_pool = SharedGenerationPool(path=self.root / ".shared_pool.json")
        self.scan()

    def scan(self) -> None:
        self._projects = {}
        if not self.root.exists():
            return
        for child in sorted(self.root.iterdir()):
            if child.is_dir() and (child / SPEC_FILE).is_file():
                try:
                    p = Project(child)
                    self._projects[p.id] = p
                except Exception:
                    continue

    def list(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": p.id,
                "name": p.name,
                "description": p.spec.get("description", ""),
                "language": p.spec.get("language", ""),
                "tags": list(p.spec.get("tags") or []),
                "hashtags": p.hashtags,
                "path": str(p.path),
                "metrics": p.spec.get("metrics", {}),
            }
            for p in self._projects.values()
        ]

    def get(self, project_id: str) -> Optional[Project]:
        return self._projects.get(project_id)

    def require(self, project_id: str) -> Project:
        p = self._projects.get(project_id)
        if p is None:
            raise KeyError(f"project '{project_id}' not found")
        return p

    def create(self, project_id: str, spec: Dict[str, Any]) -> Project:
        """Create a new project from a spec dict (validated)."""
        if not re_ident(project_id):
            raise ValueError("project id must be [a-z0-9_-]+")
        path = self.root / project_id
        if path.exists():
            raise ValueError(f"project '{project_id}' already exists")
        spec = _merge_defaults(spec)
        spec["id"] = project_id
        errors = validate_spec(spec)
        if errors:
            raise ValueError("invalid project spec: " + "; ".join(errors))
        spec["hashtags"] = normalize_hashtags(spec.get("hashtags") or [])
        path.mkdir(parents=True, exist_ok=True)
        (path / HARNESS_DIR).mkdir(exist_ok=True)
        (path / PROMPTS_DIR).mkdir(exist_ok=True)
        save_json(path / SPEC_FILE, spec)
        p = Project(path)
        self._projects[project_id] = p
        return p

    def update_spec(self, project_id: str, spec: Dict[str, Any]) -> Project:
        p = self.require(project_id)
        # Runtime-injected fields (Project.__init__ adds "dir") must never
        # be persisted — they are derived, not spec.
        spec = {k: v for k, v in spec.items() if k != "dir"}
        # Older clients / partial spec saves that do not know about hashtags
        # must not silently erase them.
        if "hashtags" not in spec:
            spec["hashtags"] = list(p.hashtags)
        merged = _merge_defaults(spec)
        # SET membership is managed ONLY through the sets API — a spec save
        # from the GUI editor (which knows nothing about tags) must never
        # silently evict the project from its sets.
        merged["tags"] = list(p.spec.get("tags") or [])
        merged["id"] = project_id
        errors = validate_spec(merged)
        if errors:
            raise ValueError("invalid project spec: " + "; ".join(errors))
        merged["hashtags"] = normalize_hashtags(merged.get("hashtags") or [])
        save_json(p.path / SPEC_FILE, merged)
        p.spec = merged
        p.spec["dir"] = str(p.path)
        p._identity_cache = None
        return p

    def delete(self, project_id: str) -> None:
        p = self._projects.pop(project_id, None)
        if p is None:
            return
        # Full wipe: the GUI already made the user type the project name
        # to confirm — no need for a partial "safety" delete here.
        shutil.rmtree(p.path, ignore_errors=True)


def re_ident(s: str) -> bool:
    import re
    return bool(re.fullmatch(r"[a-z0-9_-]+", s or ""))


# ---------------------------------------------------------------------------
# Command template substitution
# ---------------------------------------------------------------------------


def expand_command(
    step: Dict[str, Any],
    project: Project,
    candidate: str | Path,
    artifact: Optional[str | Path],
    workdir: str | Path,
) -> List[str]:
    """Build the concrete argv for a pipeline step, substituting
    placeholders, then resolving the program path."""
    prog = str(step["program"])
    args = [str(a) for a in step.get("args", [])]
    subs = {
        "candidate": str(candidate),
        "artifact": str(artifact) if artifact else "",
        "project_dir": str(project.path),
        "workdir": str(workdir),
    }
    cmd = [prog]
    for a in args:
        for k, v in subs.items():
            a = a.replace("{" + k + "}", v)
        cmd.append(a)
    # Resolve the program path against the project dir (guardrails rely on
    # it living inside the project).
    resolved = project.resolve_program(cmd[0])
    cmd[0] = str(resolved)
    return cmd
