# Spec: dev hygiene (disk bloat, self-tidying threads, lost threads)

Status: agreed 10 December 2026; revised the same day after the adversarial plan review (Opus `adversarial-reviewer`; Codex was out of quota). Decisions came from the owner's answers to the dev-hygiene brief (five questions, each answered with the recommended road). Decision record: [ADR 0002](../adr/0002-queue-own-worktree-removal.md).

## The problem

Dev folders grow because finished threads leave their worktrees behind. Four causes were measured on 10 December 2026:

- **Orca refuses self-removal.** Since 2 December Orca refuses `orca worktree rm` from a chat inside the target workspace (`caller_session_in_target_workspace`). /prune therefore leaves its own worktree behind. About 10 threads a day hit this; a coaching-repo worktree costs 4.1 GiB.
- **Cleanup parks empty worktrees.** The classifier offers Delete for a never-moved, clean worktree only when its folder is older than 3 days (`discover.py`, `NEVER_MOVED_DAYS`), and `delete_safe()` otherwise needs a moved branch. On 10 December, 9 such rows defaulted to Park and the owner deleted 8 of them by hand.
- **Nothing tidies Docker, package caches or transcripts.** Stopped and leftover test containers, old images, idle local Supabase stacks, the pnpm and uv caches, and 17.9 GiB of uncompressed session transcripts.
- **Threads get lost.** Every Orca card sits in "in-progress" with its folder name; a parked thread has no home; the Status app's WIP board shows a thread as Working only while its newest transcript line is under 60 s old; and a chat that Orca closes mid-turn leaves no trace the owner can find.

## Terms

- **Own worktree:** the worktree the current session runs in.
- **Removal queue:** `~/.claude/cleanup/pending-removals.jsonl`, one JSON object per line.
- **Drain:** the script that reads the removal queue and removes the entries that are safe now.
- **Quiet:** Orca shows no running agent for the worktree (`orca agent list`, filtered to the worktree), and the queued session's own transcript (found by `session_id`, never by scanning) was last written 15 or more minutes ago. A Claude process with its working directory inside does not by itself mean busy: Orca keeps one alive for every open chat, idle or not.
- **Conductor:** the thread register, `skills/threads/assets/register.py`.
- **Never moved:** the branch tip equals its creation point (as `discover.py` computes it, `commits_since_creation == 0`).

## The build, by area

### A. Orca unknowns (spike, first)

Three facts decide later tickets. Record them in `docs/specs/dev-hygiene-spike.md` (no absolute home paths).

1. **Removal from outside a workspace, in two states.** Create a throwaway Orca worktree and open a chat in it. State one: chat open and idle. State two: chat closed by the owner's usual route (the card's close action). In each state, from a plain shell started by launchd (not from any Orca chat), run `orca worktree rm --worktree path:<p> --delete-branch --json` without `--force`. Orca's help says that without `--force` it needs "proof that terminals and agent sessions stopped". Record the JSON result, whether the card and folder are gone, and what `orca agent list` reported for the worktree just before. Also record the result for a `path:` that no longer exists.
2. **The worktree folder setting.** Record the count from `orca worktree list --json`. Change Orca's `workspaceDir` setting to `~/LOCAL-DEV/orca-workspaces` through the Settings screen (drive it with the `orca-computer-use` skill). Confirm the card count is unchanged and existing cards still open. If any card drops, revert the setting at once and record what happened. Never write Orca's database directly. Do this when few threads run.
3. **Custom board column.** Find how a custom `--workspace-status` column such as `parked` is created (the CLI, the Settings screen, or a board action). Create it if possible and record the id.

**Gate:** if removal in state one needs `--force`, the run stops at this ticket and asks the owner one question: may the drain force-remove a worktree whose chat is open but quiet (clean, tip unchanged, tagged, secrets moved out)? If no, the drain waits for state two, and worktrees whose chats stay open fall to the weekly cleanup.

### B. Delete rule for never-moved worktrees (cleanup)

`skills/cleanup/make_brief.py`: `delete_safe()`, `default_recommendation()`, the `delete_rule` text in the row prompt, and `read_answer()` (there is no `parse_answer`).

- `delete_safe(w)` is also true when all of: the row is Abandoned (so the classifier's `live_reason` found no live session; Abandoned is the source of truth, there is no separate field); the branch never moved (`commits_since_creation == 0`, creation point known); no dirty or untracked file remains after the regenerable-output list (commit `b6d211f`); no nested worktree. **This deliberately drops the 3-day folder-age rule for such rows:** the age rule protected brand-new threads, and the live-session check already does that.
- **Ignored secret files** (`.env.local` and peers) are not a blocker: the Delete path in `apply.py` already moves them to the run's `kept/` folder (`secret_files`). Keep it that way.
- `default_recommendation(row)` runs at build time, before any writer answer. It returns Delete for such a row when `row["closings"]` is non-empty.
- `read_answer(row)`: for such a row, a writer's Delete stands; a writer's Park or Resume is overridden to Delete when `row["closings"]` is non-empty. That is the owner's rule (a closing note means the thread finished). Every other writer answer stands as today.
- `find_closings` matches loosely today (one worktree matched 7 notes). If the replay pre-ticks a row the owner kept because of a loose match, tighten `find_closings` to match on the session id or the exact worktree name. Do not change the acceptance target.
- Rows with commits keep today's rule.

### C. Removal queue (prune and a launchd drain)

- **/prune step 8** (`skills/prune/SKILL.md`): when the own worktree is Orca-managed and passed the guard, append one line to the removal queue: `{"path", "repo", "branch", "tip", "session_id", "queued_at"}` (tip = `git rev-parse HEAD`, `session_id` from the session's identity, `queued_at` in ISO 8601 UTC). Do this in place of the `orca worktree rm` Orca refuses. The closing note's **Left behind** names the worktree as "queued for removal once this chat is quiet". Keep the kill-repo and remote-branch delete steps.
- **Drain** (`skills/cleanup/drain_removals.py`, stdlib only, reusing `apply.py` and `prune_auto.py` helpers): take a lock file so two drains never overlap. For each entry, in order:
  1. If the path no longer exists, drop the entry and log `gone`.
  2. If not quiet (see Terms), keep the entry.
  3. If the tip differs from the entry, or any dirty or untracked file remains outside the regenerable list, drop the entry and log `changed, kept`.
  4. Move ignored secret files out first, exactly as `apply.delete` does (`secret_files`, `unsafe_ignored`), into `~/.claude/cleanup/drain-kept/<folder>-<hash>/`. Log what moved.
  5. Tag the tip with cleanup's scheme (`cleanup/deleted/<branch>-<YYYYMMDD>`, `apply.py`). If that tag exists on a different commit, keep the entry and log `tag clash`.
  6. Run `orca worktree rm --worktree path:<p> --delete-branch --json` (with `--force` only if the spike gate allowed it). On success drop the entry and log `removed`. On failure delete the tag again (as `apply.delete` does), keep the entry and log the error. An entry older than 7 days that still fails is dropped and logged `gave up`, so the weekly cleanup handles it.
- Rewrite the queue atomically (temp file and `mv`). Log to `~/.claude/cleanup/drain.log`, one JSON line per outcome.
- **launchd job**, every 15 minutes, installed by `drain_removals.py install` / `uninstall`, which writes the plist into `~/Library/LaunchAgents/` with paths built from `Path.home()`. No plist with a home path is committed. The plist sets a `PATH` that includes the folder holding the `orca` binary, found at install time.
- **Why launchd, not an Orca automation:** an automation starts an agent session; one every 15 minutes costs model calls for a job that needs none (ADR 0002).

### D. Card names and columns (Orca)

- **Name.** On `register.py claim`, when `orca worktree show --worktree path:<cwd> --json` says the session runs in an Orca workspace, set `--display-name "<App> · <short topic>"`. App is the repo's display name; topic is the claim's note cut to about 30 characters at a word boundary. Rename only when the card's `displayNameMode` is `automatic`: `fixed` means the owner or an earlier claim named it (on 10 December 17 of 40 cards were `fixed`). Run the Orca call in the background so the claim returns at once; failure is silent.
- **Columns.** A Stop hook sets `--workspace-status in-review` when the session's claim is `waiting-on-user`, and `in-progress` otherwise. /prune, /flush and an Agent X done bubble (`xagent-ask --done`) set `completed`. Outside an Orca workspace every call is skipped.
- **Hook cost.** `register.py list --json` takes 0.3 s (the register is 7 MB) and `orca worktree show` 0.4 s, and six Stop hooks already run. So the hook never reads the register: it reads the session-keyed state file the sign-off hook (`hooks/thread-register-signoff.py`) already writes, extended to hold the claim status and the last Orca status set. The hook returns in under 50 ms and runs the `orca worktree set` call detached, only when the status changes.

### E. Job worktree removal (jobs poller)

`skills/jobs/assets/poll.sh` adds `<checkout>-wt/<branch with / replaced by ->` per job (about line 893) and never removes it. A card reaches Done by several routes (end of run, a later ship, the owner moving it on the hub), so the poller sweeps on every tick: for each job worktree, when the hub lists its card as `done` and no reply is pending, remove it with `git worktree remove` (never Orca-managed) only if it is clean (regenerable output ignored, ignored secrets checked with `unsafe_ignored`) and its branch has no commits or every commit is on the default branch; then delete the branch. Log each removal.

### F. Docker step in the weekly cleanup

A new script step in the weekly run, results shown in the brief:

- Remove stopped containers, and running containers named `*-test-<pid>` whose pid no longer exists.
- `docker image prune -a --filter until=720h` (unused images older than 30 days).
- For each local Supabase stack, `supabase stop` (keeps its data volumes) when its repo had no dev server, commit or transcript activity for 3 days.
- Inspect each unused volume (labels, created date, and its top-level contents through a throwaway read-only, no-network container) and recommend: Keep for any volume whose contents show a database, any volume cleanup could not read, any non-empty volume of a live repo's stack, and any named volume nobody can be traced to; Remove for an anonymous volume, one whose compose stack has no repo on this machine, or an empty one. Clear removals share one brief question; each Keep is its own row saying what it holds and why. A volume is removed only when the owner ticks it. **Never pass `--volumes` to any prune.**
- Report reclaimed space. Skip the whole step, with one line in the brief, when the Docker daemon is not running.

### G. Compressed transcripts, then the monthly tidy

**Warning: a compressed session cannot be resumed with `/resume` until it is unzipped.** The owner accepted this (Q5); the settings keep transcripts for 10 years on purpose, so nothing is deleted.

Two tickets, in this order:

- **G1, readers first.** Every reader that finds a session by id or by glob learns `.jsonl.gz`: kb (`xagent/kb/sessions.py`: `find_jsonl_files`, reading, and `_session_id_from_path`, which must strip both suffixes), `register.py` `transcript_of`, `skills/jobs/assets/poll.sh` (about lines 270 and 655), `jobs.py` (about line 468), and `make_brief.find_session` (about line 189). kb keeps a byte-offset watermark per file and `_forget_deleted_files` drops rows of a deleted file, so when `x.jsonl` disappears and `x.jsonl.gz` appears, kb moves the rows and watermark to the new path instead of forgetting and re-ingesting. kb's "open the original" pointer for a compressed file prints a command that shows the line (`gzip -dc <path> | sed -n '<n>p'`). Run one kb ingest after G1 lands.
- **G2, the monthly job** (launchd, 1st of each month, installed like the drain): `pnpm store prune`, `uv cache prune`, then gzip every `~/.claude/projects/**/*.jsonl` older than 30 days, except: a session any live process holds open (`lsof`), a session named by a live conductor claim, a parked worktree, or an open job card. Write `x.jsonl.gz`, verify it decompresses to identical bytes, then delete `x.jsonl`. Log bytes saved. `pnpm store prune` removed 6.25 GB on 10 December and the next installs download more; that is expected.

### H. WIP board (Status app)

Two files in the Status repo. `scripts/wip-scan.py` today attaches register status only to claims, so a thread with no claim carries none: make it emit a per-session status from `register.py list --json`. Then `src/lib/wip/board.ts`: a thread is Working when its register status is `live` (pid alive and active in the last 15 minutes, `thread_status` in `register.py`), not when its last record is under 60 s old. A bare pid check is wrong: every open idle chat has a live pid. Keep the claim order in `columnFor` (Waiting on you and Watching claims still win). Cards quiet for more than 24 hours fold into one collapsed group at the foot of their column, with a count.

### I. Parked column

When cleanup parks an Orca worktree, it also sets `--workspace-status parked` (the column id from the spike). When the park ends and the row returns in the weekly brief, it sets the status back to `in-review`. A non-Orca park is unchanged. If the spike found no way to make a custom column, this ticket stops and says so.

### J. Coaching-repo clone prototype

The coaching repo (the owner's largest personal repo) tracks 4.4 GB, so each Orca worktree costs 4.1 GiB.

1. On a throwaway coaching-repo worktree: record `df` free space. For each tracked file whose blob id matches the main checkout's (`git ls-files -s` in both), replace the worktree's copy with `cp -c` from the main checkout (an APFS clone). Run `git update-index --refresh`. Record `df` again.
2. Pass when: `git status` is clean, Orca still lists and opens the card, an edit to a cloned file does not change the main checkout's file, and free space drops by less than 0.5 GiB for the worktree.
3. On pass, wire it as the coaching repo's Orca setup step (find how Orca runs a repo setup hook: `orca worktree create --setup run`). On fail, stop and give the owner the choice: b) coaching-repo chats in the main workspace, or c) keep full worktrees.

### K. Lost thread finder

Add `/threads lost` (`skills/threads`). List sessions from the last 14 days where: the `cwd` is in an Orca workspace; the last record is not a final reply (no closing note in `~/.claude/closings/` for the session, and no state line of `Committed` or later in the last assistant text); and Orca no longer shows the chat (`orca agent list`). For each: repo, Orca display name if the worktree still exists, first user message (first 120 characters), last activity in AEST, and how to get it back (open the workspace or recreate it from its branch, start a chat, `/resume`, pick the session id shown). End with a line naming `orca search "<words>"` for full-text search. Stream transcripts line by line; never read one whole into context.

## What this does NOT include

- Moving the three content repos from pnpm 9 to pnpm 11 (frees 6.7 GiB). Its own handoff later.
- Aligning Playwright versions across repos. Waits for the next dependency bump.
- Deleting any Docker volume, any transcript, or any worktree with unmerged commits without the owner's tick.
- Writing Orca's database or settings files directly.
- A resume button anywhere (Tic, Navigator, Agent X). The Parked column is the home for parked threads.
- Changing where existing Orca worktrees live. Only new ones move.
- Re-installing the weekly cleanup automation (done 10 December).

## Acceptance, per area

| Area | Test |
| --- | --- |
| A | The spike file answers all three questions with the command output. |
| B | Replaying the 10 December run (its `rows.json`, its `discover.json` for `commits_since_creation`, creation point and nesting, and its saved `abandoned/*.answer.md`) pre-ticks Delete on exactly the 8 rows the owner deleted that had no commits, and on no other row. The replay reads the real run folder at test time; the committed unit tests use synthetic rows only. |
| C | A test thread that runs /prune is gone within 30 minutes of its chat going quiet (or closing, per the spike). A thread reopened and edited inside the window is kept, and the log says `changed, kept`. |
| D | A new Orca thread shows its topic, moves to in-review after one ask, and to completed after /prune. A card the owner renamed keeps its name. |
| E | A finished job-board triage run leaves no worktree. |
| F | A weekly run removes a seeded stopped container and lists a seeded unused volume as a row without deleting it. |
| G | G1: kb finds a phrase from a compressed transcript and prints a pointer that shows the line. Session count in kb is unchanged after compression, and the cleanup brief still finds a compressed session. G2: a dry run lists the files it would compress and skips a held one. |
| H | With N live register threads, the board shows N Working cards. |
| I | A parked Orca worktree's card sits in Parked; ending the park moves it to in-review. |
| J | Pass or fail recorded with both `df` readings; on pass, a new coaching-repo Orca worktree costs under 0.5 GiB. |
| K | A chat closed by hand mid-turn appears in `/threads lost`. |
