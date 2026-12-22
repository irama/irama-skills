# Spec: finished runs stop showing as abandoned, and /cleanup asks one question per run

Status: agreed 22 December 2026 (planning thread, from the /cleanup run of that morning); revised the same day after the Codex plan review (six P1 findings folded in). Decision record: [ADR 0004](../adr/0004-a-run-lands-by-its-conductor-record.md). Builds on [the cleanup spec](cleanup.md) and [the conductor spec](conductor.md).

## The problem

The weekly /cleanup run of 22 December 2026 put 116 worktrees in Abandoned. About 100 of them held finished work. Five causes produced them:

| Cause | Worktrees | Where |
|---|---|---|
| a) The conductor's `cleanup()` removes only the ticket worktrees listed in the run's `state.json`. The driver never writes them there, so every ticket worktree survives the landing. | 70 | `skills/conductor/assets/loop.py` `cleanup()` |
| b) A run session that ends on an API timeout writes no `finished.json`. The loop raises a `stall`, and the exception session for it can run out its 45-minute cap without deciding. Two of those block the run. | 17 | `loop.py` `settle()`, `programme.py` `EXCEPTION_CAP` |
| c) Job Inbox sweeps Done cards each tick, but it kept all 11 XCOACH job worktrees, and it prints nothing when it keeps one. | 11 | `skills/jobs/assets/sweep_done.py` |
| d) /cleanup finds landing by ancestry, patch-id (`git cherry`) and tree (`merge-tree`). A conductor ticket branch carries merges from its integration branch, and later tickets in the same run rewrite its lines, so none of the three can ever match after a squash landing. | about 80 (overlaps a) | `skills/cleanup/discover.py` `classify_one()` |
| e) Two lists of "files that rebuild themselves" exist. The conductor's (`loop.py` `CACHE_DIRS`) is shorter than cleanup's (`prune_auto.py` `ARTEFACT_*`), and both miss some entries. | 19 | `loop.py` `unique_files()`, `prune_auto.py` `is_artefact()` |

The brief then asked one question per worktree (107 that week), with Park as the default.

## What this builds

### 1. One list of files that rebuild themselves (causes c and e)

- `prune_auto.is_artefact()` is the only list. The conductor's `unique_files()` imports it (the jobs sweep already does) and drops `CACHE_DIRS`.
- Add: `.pytest_cache` (any depth), the whole `.agent-surface/` folder, `.claude/rules/xcoach-front-desk.md` (the xcoach plugin writes it into every checkout). Keep `.husky/_` and `*.tsbuildinfo`.
- `sweep_done.py` prints one line per Done job worktree it keeps, with the guard that kept it. A kept worktree is no longer silent.
- **Not** on the list: anything under `.scratch/` (screenshots, handoffs). Those stay unique files, so a landed run's worktree that holds them reaches the owner as a question with Delete as its default (section 4).

### 2. Conductor teardown finds ticket branches by run id (cause a)

- `cleanup()` adds every local branch `ticket/*-<run_id>` to its candidates, where `<run_id>` is the basename of the run's `run_dir`. Their worktrees follow by branch, as they do now.
- **Fail closed on ownership.** The name match is used only when `<run_id>` has the driver's generated shape (`<YYYYMMDD>T<HHMMSS>-<slug>-<4 hex>`) and no other run in any programme for the same repo has the same run id. Otherwise the candidates come from the run's records alone, as today. A run id such as `foo` must never match `ticket/x-bar-foo`.
- The safety checks do not change. A branch goes only when its tip is an ancestor of `landed_sha` or of `finished_tip`. A worktree with tracked changes, a foreign lock or unique files is left and reported.
- The driver SKILL.md sentence that says the conductor removes the ticket worktrees becomes true. The driver writes nothing new.

### 3. The loop resumes a session that died on an API error (cause b)

- When a `run` attempt ends with no `finished.json`, `settle()` reads the last JSON object in the attempt's log (`<programme-dir>/attempts/<attempt-id>.log`, written with `--output-format json`). If its `terminal_reason` is `api_error` and its `session_id` equals the attempt's recorded `session_id`, the run is resumed instead of stalled.
- **One atomic programme operation** (a new `programme.py`/`loop.py` op, applied through `P.transact`) settles the attempt, increments `api_retries` on the run, stores `resume_session_id` on the run, and moves the run to `waiting`. `EXCEPTION_CAP` is not touched: API retries have their own counter.
- The next start of that run consumes `resume_session_id` into exactly one new attempt and clears it in the same write. That attempt's argv **omits `--session-id`** and passes `--resume <id>` (Claude refuses `--session-id` with `--resume` unless `--fork-session` is given, and a fork would be a different session). The attempt records the resumed id as its `session_id`.
- At most 2 such resumes per run (`API_RETRY_CAP = 2`). The third API error raises the `stall` as today.
- Any other ending (no log, unreadable JSON, a mismatched session id, another `terminal_reason`) raises the `stall` as today.

### 4. /cleanup reads landing from the conductor's record (cause d)

- **Keep `load_runs()`** (it protects active stand-alone driver runs). Add a separate programme index: every run under `~/.claude/state/programmes/*/programme.json`, loaded once per scan, keyed by repo realpath and run id. Inject it into `classify_all()` and into `prune_auto`'s fresh re-check (`fresh_facts()`), so both use the same index.
- A run counts as landed when its `status` is `landed`, it has `landed_sha`, `run_dir` and `finished_tip`, and `landed_sha` is an ancestor of the repo's `origin/<default>` (local default when the repo has no origin). **A run record missing any of those fields gives no landed signal**, and the worktree falls back to the existing git checks.
- A worktree belongs to a run when the match is unambiguous within its repo: its branch ends in `-<run_id>` (same shape rule and uniqueness rule as section 2), or equals the run's `branch`, or its path is the run's `_run.work`. Two candidate runs means no match. `run_id_of(branch)` is one shared helper, also used by the brief.
- A worktree of a landed run whose tip is an ancestor of the run's `finished_tip` or `landed_sha` is treated as merged on the remote. It then goes through the existing rule 4 blockers (clean, no live session, no nested worktree) to Pruned.
- **Recheck just before removal.** `prune_auto.remove_one()` re-reads the worktree's tip and `git status` immediately before the destructive call and refuses when the tip differs from the classified tip or the tree is not clean. This closes the gap between classification and removal for every Pruned row, not only run rows.

### 5. The brief asks one question per run (the owner's format, approved 22 December 2026)

- **A run row is a first-class row.** `build_rows()` groups Abandoned worktrees that belong to one run (section 4's matching, or the shared run id for a stand-alone driver run) into one run row with its own key (`run-<repo>-<run_id>`), its member worktrees, and one row-writer prompt for the whole run (not one per worktree). A worktree with no run keeps its own row.
- Each run question shows three lines:
  - `Run mission: <what the run set out to do>` (the programme label, or the driver run's ticket titles).
  - `Status: <keyword> - <detail>.` The keyword is one of the existing `STATUSES` (for example `Finished -> Committed`).
  - `Why it stopped: <reason>.` (for a conductor run, its `blocked_reason` or last event).
- **Mixed states inside one run:** the run's status is its least finished member (an unlanded commit anywhere makes it unlanded). Members with unique files or tracked changes are listed by name under the question.
- Options, in recommender order: **Merge and push**, **Resume** (needs a handoff, or a conductor run), **Delete** (for a landed run or an idempotent job), **Investigate**, **Park**. Park is recommended only when the owner is coming back.
- Default: `Resume, complete the work, and flush all` for a run that has not landed; `Delete all` for a landed run.
- Finished runs share one consolidated question, as `bulk-finished` does now. Each line there gives one status for the whole run (for example `Finished -> Pushed`), and its why line reads `All work complete`.
- **`apply.py` executes a run row once.** Delete and Park fan out to every member worktree, each through the existing per-worktree safety path. Resume, Merge and push, and Investigate run once per run, never once per member.
- Target: under 15 questions in a normal week. Measured by rendering the 22 December 2026 `discover.json` fixture.

### 6. Investigate, and Resume for a run

- `resume.py` gains a run launch: one thread per run, targeted at the run's work worktree (or the repo's main checkout when that worktree is gone). It no longer needs a handoff for a conductor run.
- **Investigate** launches with a read-only prompt: read the run, its worktrees and its logs, then write a closing note that says what finished, what did not, and the recommended road. It changes no file in any worktree.
- **Resume** for a conductor run launches `/conductor <programme-id>` with an instruction to resume the named run and then run `/flush`. `ALLOWED_VERBS` gains `/conductor`. The owner's tick on that option is the approval for the flush. Resume for a stand-alone driver run keeps the handoff path it has today.

## What this does NOT include

- No Stop hook for an interactive thread that ends on "API Error" (handoff item 7). Headless runs get the retry in section 3. Whether a Stop hook fires on an API-error turn is unproven.
- No change to how the driver names ticket branches or writes `state.json`.
- No backfill run. The ticket worktrees that exist now go on the next /cleanup, through section 4.
- No change to the context-checkpoint path, which also arrives as a `stall`. That path works today.
- No change to the 45-minute exception cap. A later run can look at exception sessions that time out without deciding.
- No new auto-prune of `.scratch/` files.

## Acceptance for the whole programme

- `/cleanup --discover-only` on this machine puts every remaining ticket worktree of a landed conductor run in Pruned, not Abandoned.
- A test conductor run that lands leaves no `ticket/*-<run_id>` worktree or branch.
- A simulated run attempt whose log ends with `terminal_reason: api_error` is resumed with `--resume`, not stalled.
- The brief rendered for one run with 16 Abandoned worktrees shows 1 question.
