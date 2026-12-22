# 03: A conductor run that lands leaves no ticket worktree behind

**Spec:** [docs/specs/cleanup-fixes.md, section 2](../../../specs/cleanup-fixes.md). ADR 0004, decision 2.

**What to build:** after a run lands, the conductor's `cleanup()` removes every `ticket/*-<run_id>` worktree and branch along with the run worktree and integration branch, under the same safety checks it uses today.

**Blocked by:** 01 (loop.py `unique_files`), 02 (the run id shape rule).

**Status:** ready-for-agent

## What to do

- In `skills/conductor/assets/loop.py` `cleanup()`, add to `recorded` every local branch under `refs/heads/ticket/` whose name ends in `-<run_id>`, where `<run_id>` is `basename(r["run_dir"])`.
- Use the name match only when `<run_id>` has the generated shape (same rule as ticket 02's `run_id_of`) and no other run in any programme file for the same repo has the same run id. Otherwise keep today's record-only behaviour.
- Leave every existing guard as it is: ancestry of `landed_sha` or `finished_tip`, foreign lock, tracked changes, `unique_files()`.
- Update the comment above `recorded` (it says candidates come only from the run's records) and `skills/driver/SKILL.md` "Worktrees" paragraph so both describe the name match.
- Update `docs/specs/conductor.md` where it describes cleanup.

## Traps

- Codex: a short or reused run id (`foo`) would match another run's branch (`ticket/x-bar-foo`), and ancestry does not save a branch whose tip is shared history. The shape and uniqueness rules are the guard; test them.
- The driver writes no `branch`/`worktree` per ticket into `state.json`. Do not change the driver to do so (ADR 0004, rejected alternative).
- A ticket blocked mid-run has commits outside `finished_tip`: it must be left, with its branch, and reported in `left`.

## Acceptance

- [ ] `test_loop.py`: a landed run with three ticket branches `ticket/0N-abcd-<run_id>` (each with a worktree) and an empty `state.json` ticket list: `cleanup()` removes all three worktrees and branches, the run worktree and `driver/<run_id>`.
- [ ] Same fixture plus a ticket with a commit not in `finished_tip`: that one is in `left` with its branch kept.
- [ ] A run whose id is `foo` (wrong shape) removes no `ticket/*-foo` branch; two programmes holding the same run id for one repo remove no name-matched branch.
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.
