# ADR 0004: a run's worktrees count as landed by the conductor's record, and /cleanup asks per run

Status: accepted, 22 December 2026. Spec: [cleanup fixes](../specs/cleanup-fixes.md).

## Context

The /cleanup run of 22 December 2026 put about 100 finished worktrees in Abandoned. Most were conductor ticket worktrees whose run had landed with a squash. A ticket branch is cut from the run's integration branch and merges it back, and later tickets rewrite its lines. So its tip is never an ancestor of main, its patches never match main's (`git cherry`), and merging it into main never yields main's tree (`merge-tree`). Git history alone cannot show that it landed.

## Decision

1. **The conductor's record decides landing.** A worktree belongs to a run when its branch ends in `-<run_id>`. The run has landed when its `programme.json` status is `landed` and its `landed_sha` is on the remote default branch. A tip that is an ancestor of the run's `finished_tip` is part of what landed.
2. **The conductor removes ticket branches by name** (`ticket/*-<run_id>`), behind the existing ancestry checks, rather than by a list the driver writes. The name match is used only for a run id of the driver's generated shape that is unique within its repo; anything ambiguous falls back to the run's own records.
3. **One list of rebuildable files**, in `prune_auto.py`, used by cleanup, the conductor and the jobs sweep.
4. **The loop itself resumes a session that ended on an API error**, up to twice per run, rather than raising a stall for an exception session to judge.
5. **The cleanup brief asks one question per run**, in the owner's three-line format.

## Rejected alternatives

- **The driver writes `branch` and `worktree` per ticket into `state.json`.** The driver is a model following a skill. A missed write leaves the worktree behind again, and the run id in the branch name is already exact.
- **Detect landing by changed-file equality with main.** A file a later ticket rewrote differs from main, so it gives false negatives on exactly these branches. Where it would match, `merge-tree` already matches.
- **Treat everything under `.scratch/` as rebuildable.** It holds handoffs and review screenshots the owner may want. It stays a question, defaulting to Delete for a landed run.
- **A Stop hook that offers Retry after an API error.** Unproven trigger, and the headless case is the costly one.
- **Raise the exception cap.** The exception sessions timed out without deciding; more of them cost more and decide the same.

## Consequences

- A landed run's ticket worktrees go on the next conductor tick (new runs) or the next /cleanup (old runs).
- /cleanup now reads `~/.claude/state/programmes`. A machine with no programmes behaves as before.
- A worktree from a programme that was deleted by hand loses the landed signal and falls back to the git checks.
