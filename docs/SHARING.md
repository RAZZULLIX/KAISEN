# Hashtags — sharing generations between same-code projects

Project hashtags are a lightweight, opt-in way for projects that edit the
same code to share generated candidates without sharing prompts, goals or
scores.

## How it works

- A project can declare `hashtags` in `project.json`, e.g.
  `"hashtags": ["fast-main"]`. The UI shows them as `#fast-main` chips and
  offers a single optional field in Project settings. KAI:
  `HASHTAGS`, `HASHTAGS <pid>`, `HASHTAGS SET <pid> #fast-main,#speed`.
- Every project has a **code identity** derived from its baseline source
  plus build script (`data.code_identity` can override it explicitly).
  Two projects are drop-in compatible only when their code identities match.
- **One shared generation sequence per code identity.** Projects sharing
  the same code draw generation numbers from one group counter, so the
  same candidate has the same generation number in every sibling project.
- **Semantic dedupe = one generation.** Generation identity uses Kaisen's
  `semantic_hash` (language-aware normalization), not byte identity. Same
  semantic code is **one generation** in the pool; re-publishing it does
  not add a second entry, does not renumber it, and a project that
  generated the same code locally aligns to the existing shared generation.
- **Valid candidates** are published after build/verify/score. A sibling
  running project with **at least one common hashtag and the same code
  identity** pulls the candidate and evaluates it **once for itself**
  through its own build → verify → score → constraints → goal pipeline.
  `constraint_violated` candidates are published too and **evaluated by
  siblings**, because constraints differ per project: a candidate rejected
  by the source project's constraint can be valid for another. It records
  `shared_from` provenance and keeps its own champion.
- **Failures are shared to save worker time.** `build_fail`, `verify_fail`,
  `score_fail`, `no_score` and `protected_data_modified` are published
  under the same shared generation. A sibling with the same hashtag + code
  identity records the inherited failure in its history (same gen number,
  `SHARED[source/genN] inherited failure`) and skips re-running the same
  work. Guardrail/scope/dangerous-code failures are not published.
- **Historical backfill on join - persisted, not repeated on every start.**
  The shared pool (entries, generation numbering, and per-project completed
  backfill marks) is persisted to `projects/.shared_pool.json`. An engine
  backfills its valid history and shareable failures in the transient
  **`JOINING`** state only the first time it joins a hashtag/code-identity
  group, or when its hashtags/code identity change. On later KAISEN starts
  with unchanged settings, the persisted mark makes backfill a no-op: no
  JOINING state, no rescan of old runs, and no republishing/rejoining of
  generations already in the group. Change hashtags, prompts, constraints,
  or goals live via Project settings, the API, or KAI without restarting
  the server; changing hashtags forces a one-time re-backfill.
- **Complete dedupe.** Every own historical run hash is reserved in
  `seen_hashes.json`; a project never re-evaluates its own prior program
  when it arrives back through the pool. Shared code is reserved once per
  receiving project; `constraint_violated` is re-evaluated under the
  receiver's constraints, while shared build/verify/score failures are
  recorded without a worker run. Seen-hash updates are serialized under one
  lock across local dedupe and shared imports, inherited failures reserve
  their hashes immediately, and backfill also reserves `shared_from`
  history hashes (which have no run directory) so restarts cannot re-join
  an already-inherited failure.
- Projects without hashtags never consult the pool; there is no behavior
  change for ordinary projects.

## Why the code identity matters

Hashtags alone are not enough: `#fast` may describe a project editing
`compressonium.cpp`, another editing `libbsc_backend.hpp`, and another
editing `CM.hpp`. Their candidates are not drop-in compatible. The pool
only shares between equal code identities, so a `#fast-main` candidate is
shared between the ratio and speed projects that edit the same baseline
file, while a `#fast-lzp` candidate stays with projects editing that header.

## API / files

- Project spec: `hashtags: ["fast-main"]` (leading `#` accepted, normalized
  to lower-case without `#`).
- `PUT /api/projects/{pid}/hashtags` `{"hashtags": [...]}` — update live.
- `PUT /api/projects/{pid}/spec` — prompts, constraints, goals and hashtags
  changes apply on the next generation without restarting the server.
- Shared pool lives in the server process and is persisted at
  `projects/.shared_pool.json`; entries are keyed by semantic code hash +
  code identity and a code has one shared generation number. Candidate
  files remain in each project's `runs/gen_*` directory with `source.txt`
  provenance; each project's `state.json`, `history`, `results.csv`,
  `seen_hashes.json`, and `runs/` are the durable record.
- KAI commands: `HASHTAGS`, `HASHTAGS <pid>`,
  `HASHTAGS SET <pid> <tag>[,<tag>...]|none`.
