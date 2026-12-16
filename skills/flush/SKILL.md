---
name: flush
description: Run the whole shipping pipeline end-to-end — /commit, /merge, /push, /prune — skipping the steps that don't apply. Use when the user says "flush", "ship it all", "take it all the way to prod", or invokes /flush. Pushes prod, so it is only ever user-invoked (an Agent X answer to an ask this thread posted counts as the user invoking it).
---

Flush the current work all the way out: **`/commit` → `/merge` → `/push` → `/prune`**, running only the verbs that are relevant to the repo's actual state. It is exactly the four-verb flow from `~/.claude/docs/multithread-workflow.md`, invoked in one word instead of four turns.

**Which repos `all` covers: the repos the job touched, never the whole workspace.** The job is
the piece of work this thread is doing. If the thread picked up a handoff, the job also includes
the threads earlier in that handoff chain. A repo is in scope when the job edited, committed,
merged or made a worktree in it. A repo the job only read is not in scope. Before the first
mutation, list the in-scope repos and say how you know each one (this thread's edits, or the
handoff that names it). Name any other repo that has pending work in one line, and leave it
alone: other threads ship their own repos. (A flush once ran across ten repos for a job that
touched one, and it pushed other threads' unreleased commits.)

**Inside an in-scope repo, `/flush all` means ALL: every branch and worktree, including other threads' merged-but-unpushed work.** Passing `all` is the user authorising exactly that, so `/push`'s "extra commits in the range" guard does not apply: name whose commits they are in the report and ship them. Stopping to ask makes the user repeat an instruction they already gave in full.

**`all` is not limited to the work this thread did.** It also covers uncommitted and untracked files in the main checkout (briefs, handoffs, plans, scratch files), whichever thread wrote them, and orphan worktree folders that `git worktree list` no longer shows. `/commit` stages them with `git add -A`. Only a gate failure, a sensitive file or an obsolete artefact (for example a snapshot entry no test writes) is left out, and the report names each one with its reason. A report that says "nothing this thread touched is left" while the editor's Source Control list still shows changes is an incomplete `/flush all`.

**Invoking `/flush` IS the explicit request for every verb in it — including `/push`.** That is the whole point of the verb, so it does not re-ask for permission to merge or deploy. This is the one place where the standing "never merge or push without being asked" rule is already satisfied up-front: the user asked, by name, for the pipeline. Nothing else — not "go", not "ship it", not a green gate — expands into a `/flush`.

## Read the state first, then pick the verbs

Do NOT run all four blindly. Establish state before touching anything, in parallel:

    git rev-parse --show-toplevel
    git rev-parse --abbrev-ref HEAD
    git status --short
    git log --oneline @{u}..HEAD
    git worktree list
    git branch -vv

Then include each verb only if it has work to do:

| Verb | Include when | Skip when |
|---|---|---|
| `/commit` | working tree is dirty | tree is clean — say "nothing to commit", don't fake an empty commit |
| `/merge` | HEAD is a feature branch, or unmerged local feature branches exist | already on the default branch with no feature branches |
| `/push` | local default branch is ahead of its remote | nothing ahead — say so |
| `/prune` | merged worktrees/branches exist | no worktrees beyond the main checkout |

**Say which verbs you're running and which you're skipping, and why, before the first mutation.** A `/flush` on a clean trunk with nothing ahead should do nothing and report that — not manufacture work.

## Running the verbs

Invoke each applicable skill and follow it in full — `/flush` orchestrates the other verbs and reimplements none of them. Do not inline a shortcut version of any verb; their gates exist for a reason.

Order is fixed and non-negotiable: **commit → merge → push → prune**. Each step's output is the next step's input, and `/push` must run against a `main` that already has the branches merged into it.

**Stop the pipeline at the first failure.** A red gate, a merge conflict, a failed migration, a build error — halt, report where it stopped and why, and leave the remaining verbs unrun. A half-flushed repo is recoverable; a force-pushed one is not. Never work around a gate to keep the chain moving.

## Hard rules inherited from the verbs

These come from the underlying skills and `/flush` does not soften any of them:

- **`/push` owns the migration gate.** Migrations hit the prod DB *before* the push that triggers the deploy. If the diff touches migrations or schema, `/push` applies them first — no exceptions.
- **UI diffs need `/verify-ui`** before the commit lands, and a browser/e2e run if the project has that tier. Typecheck and unit tests do not catch render-time crashes.
- **Never force-push, never rewrite shared history.** If `/push` would need either, stop and ask.
- **A sensitive tracked file in the diff (a committed `.env`, a key) halts the flush.** Flag it; do not commit it.
- **`/flush` claims nothing itself.** Each verb claims and releases its own key in the
  cross-thread work register. Do not claim `<repo>:flush` — there is no such key, and
  a claim the verbs do not know about is one they will not release.
- **One repo, unless `all`.** Bare `/flush` acts on the repo containing the cwd. `/flush all` acts on the job's repos (see above). If the user meant a different repo, stop and say so rather than `cd`-ing on their behalf.

## Report

Finish with a one-line-per-verb read-out — what ran, what it did, what was skipped:

    /commit  → 3 files, feat(x): …
    /merge   → skipped (already on main, no feature branches)
    /push    → 7546fe8 → origin/main, no migrations, deploy green
    /prune   → skipped (no worktrees)

Then the deploy's actual state — confirmed live, or still building, or failed. Never report a deploy as done on the strength of the push alone.

**The report is the last thing in the turn, with no tool call after it.** Orca folds everything
written before a turn's final message into a collapsed "Worked for…" line. A report followed by one
more command is hidden, and the thread seems to end on whatever came after it (2026-12-08). So run
every command first, `/prune` step 8 included, then write the report once.

**Its state line is `### Flushed`, and its first sentence says the work is live and the chat is safe
to close.** This holds when Orca refuses to remove this thread's own worktree: name the leftover
folder in one line. Use a lesser verb only when a verb the flush needed did not finish, and say which.
After the report, a background listener that stops gets no reply.
