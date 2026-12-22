# 01: One list of files that rebuild themselves, and a jobs sweep that says why it kept a worktree

**Spec:** [docs/specs/cleanup-fixes.md, section 1](../../../specs/cleanup-fixes.md). ADR 0004, decision 3.

**What to build:** cleanup's auto-prune, the conductor's teardown and the Job Inbox Done sweep all judge "is this file safe to lose" from one list, and that list covers the files that blocked removal on 22 December 2026. When the Job Inbox sweep keeps a Done job's worktree, its log says which guard kept it.

**Blocked by:** None (can start immediately).

**Status:** ready-for-agent

## What to do

- `skills/cleanup/prune_auto.py` `is_artefact()` stays the only list. Add `.pytest_cache` (any depth, as a folder name), the whole `.agent-surface/` folder (replace the two single-file entries), and the path `.claude/rules/xcoach-front-desk.md` (the xcoach plugin writes it into every checkout).
- `skills/conductor/assets/loop.py` `unique_files()` imports `is_artefact` from the cleanup skill (the same `sys.path` route `skills/jobs/assets/sweep_done.py` uses) and drops `CACHE_DIRS`. Keep its symlink rule and its `(git status failed)` fail-closed line.
- `sweep_done.py`: for every Done job worktree it skips, print one line `JOB-<id> kept <path>: <guard>` (guards: not at the poller's path, dirty, no default ref, commits outside default, unique ignored files (list up to 5), live, run record present). An idle tick with no Done job branches still prints nothing.

## Traps

- Do NOT add `.scratch/` or any screenshot folder to the list. Those are a question for the owner (spec section 1, last bullet).
- `loop.py` runs under launchd with no working folder: build the import path from `__file__`, never from the cwd. If the import fails, `unique_files()` must fail closed (report the worktree as holding unique files), never treat everything as an artefact.
- The cleanup skill is a sibling folder in the same repo; both skills are symlinked into `~/.claude/skills`. Resolve with `os.path.realpath(__file__)`.
- The 11 XCOACH job worktrees of 22 December 2026 are gone, so the cause is inferred (the xcoach-front-desk file). The new keep lines are how the next one is diagnosed; do not guess further.

## Acceptance

- [ ] `is_artefact` returns True for `.pytest_cache/v/x`, `tools/travel/.pytest_cache/y`, `.agent-surface/anything.json`, `.claude/rules/xcoach-front-desk.md`, `.husky/_/h`, `tsconfig.tsbuildinfo`; False for `.scratch/shots/a.png` and `.claude/rules/other.md`. One test each in `test_prune_auto.py`.
- [ ] `loop.py` no longer defines `CACHE_DIRS`; a `test_loop.py` case shows a worktree holding only `.husky/_/h`, `.agent-surface/conformance.json` and `.claude/rules/xcoach-front-desk.md` gives `unique_files() == []`.
- [ ] A `test_loop.py` case shows a failed import makes `unique_files()` return a non-empty list.
- [ ] `test_sweep_done.py`: a Done job worktree holding an unsafe ignored file prints a `kept` line naming it; one holding only `xcoach-front-desk.md` is removed.
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.
