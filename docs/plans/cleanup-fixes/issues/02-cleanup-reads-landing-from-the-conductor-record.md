# 02: /cleanup puts the worktrees of a landed conductor run in Pruned

**Spec:** [docs/specs/cleanup-fixes.md, section 4](../../../specs/cleanup-fixes.md). ADR 0004, decision 1.

**What to build:** `/cleanup --discover-only` puts every remaining ticket, integration and run worktree of a landed conductor run in Pruned instead of Abandoned, and auto-prune removes it safely. Squash landings stop reading as "N commit(s) on no default branch".

**Blocked by:** 01 (prune_auto.py).

**Status:** ready-for-agent

## What to do

- In `skills/cleanup/discover.py`, add a programme index built once per scan from `~/.claude/state/programmes/*/programme.json` (home passed in, as the other loaders do), keyed by repo realpath, holding each run's `id`, `status`, `landed_sha`, `finished_tip`, `branch`, `run_dir`, run id (basename of `run_dir`), and `_run.work` from the run's `state.json` when readable.
- Add `run_id_of(branch)`: returns the trailing run id only when it has the driver's generated shape `<YYYYMMDD>T<HHMMSS>-<slug>-<4 hex>`, else None. The brief (ticket 05) and the conductor (ticket 03) use the same shape rule.
- Match a worktree to a run only when exactly one run in its repo matches (branch suffix, run `branch`, or `_run.work` path). Two candidates: no match.
- A run is landed when `status == "landed"`, `landed_sha`, `run_dir` and `finished_tip` are all present, and `landed_sha` is an ancestor of `origin/<default>` (local default when no origin). Any missing field: no signal, existing git checks only.
- In `classify_one`, a matched worktree of a landed run whose tip is an ancestor of `finished_tip` or `landed_sha` counts as `merged_remote`. Everything else in rule 4 (clean, moved, blockers) is unchanged.
- **Keep `load_runs()`** exactly as it is; it protects active stand-alone driver runs.
- Pass the index into `classify_all()` and into `prune_auto.fresh_facts()` so the fresh re-check agrees.
- In `prune_auto.remove_one()`, immediately before the destructive call, re-read the tip and `git status --porcelain`; refuse (and report) when the tip differs from the classified tip or the tree is not clean. This applies to every Pruned row.

## Traps

- Codex found the active-run protection lives in `load_runs()`; replacing it would let cleanup delete a running stand-alone driver run. Add, do not replace.
- One of 29 landed runs on this machine lacks `run_dir`, `branch` and `finished_tip`. It must fall back, not crash and not match.
- A ticket blocked mid-run has commits that are not in `finished_tip`: ancestry fails, so it stays Abandoned. Keep it that way.
- Never read `discover.json` or the programme files whole into context while working; stream them with Python.
- Keep absolute `/Users/...` paths out of every file: the repo is public. Fixtures build temp repos.

## Acceptance

- [ ] `test_discover.py`: a temp repo with a squash-landed run (integration branch merged into ticket branches, later ticket rewrites an earlier line) and a programme fixture classifies every ticket worktree Pruned; the same fixture with `status: "blocked"` classifies them Abandoned.
- [ ] Tests for: run record missing `finished_tip` (fallback), ambiguous run id (two runs, same id, same repo: no match), run id `foo` does not match branch `ticket/x-bar-foo`, ticket tip with one extra commit (Abandoned).
- [ ] `test_prune_auto.py`: a worktree whose tip moves (or gains an untracked file) after classification is not removed, and the failure names why.
- [ ] Live check, read-only: `python3 skills/cleanup/discover.py` with its discover-only flag on this machine; report how many `ticket/*` worktrees of landed runs are Pruned vs Abandoned (expect none Abandoned unless dirty or holding unique files; list any that are, with the reason).
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.
