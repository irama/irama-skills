# ADR 0002: a thread queues its own worktree for removal, and a launchd drain removes it

Status: accepted, 10 December 2026. Spec: [dev hygiene](../specs/dev-hygiene.md).

## Context

Since 2 December 2026 Orca refuses `orca worktree rm` from a chat inside the target workspace (`caller_session_in_target_workspace`). Its refusal says to run the same command from another workspace. /prune runs inside the thread it is closing, so its own worktree always stays behind until a weekly cleanup run. About 10 threads a day hit the refusal, and some worktrees cost 4 GiB each.

Separately, cleanup's delete-safe check required at least one commit, so a never-moved, clean, abandoned worktree defaulted to Park, though Delete loses nothing.

## Decision

1. /prune appends its own Orca worktree to a removal queue file. A launchd job runs every 15 minutes and removes an entry only when the worktree is quiet (Orca shows no running agent there, and the queued session's transcript is 15 minutes old), its tip and files match the entry, ignored secret files are moved out, and the tip is tagged first. A Claude process inside the folder does not mean busy: Orca keeps one alive for every open chat.
2. The drain is a plain stdlib script run by launchd, not an Orca automation. An Orca automation starts an agent session; running one every 15 minutes costs model calls for a job that needs none, and would itself run inside Orca.
3. Cleanup treats a never-moved, clean, Abandoned worktree with no nested worktree as delete-safe, whatever its folder age. The 3-day age rule protected brand-new threads; the live-session check already does that. It defaults to Delete when the row writer picks Delete or a closing note names the thread, and a closing note overrides a writer's Park.

## Rejected alternatives

- **A Remove button on the Agent X done bubble.** Needs a click per thread; the point is no click.
- **Leave it to the weekly cleanup.** Worktrees pile up for up to a week; about 70 a week at current rates.
- **`--force` from inside the thread.** Orca refuses it from inside regardless, and force-stopping a chat that is still writing its reply loses the reply.
- **Delete rule for Job Inbox worktrees only.** Leaves every question-only thread parked for 30 days.

## Consequences

- A thread reopened within 15 minutes and edited is kept: the tip or file check fails, and the entry is dropped with a log line.
- Every removed tip stays restorable from its `cleanup/deleted/...` tag.
- If the spike finds Orca needs `--force` to remove a workspace with an idle open chat, this decision returns to the owner before the drain is built.
