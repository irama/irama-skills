# Spike: three Orca unknowns (dev hygiene, area A)

**The call:** an outside shell can remove a clean Orca worktree without `--force` in both chat states (open and idle, and closed), so the drain needs no human gate and no force flag. The price: the worktree folder setting moved only new worktrees (existing cards stay where they are), and a `parked` board column cannot be created from the CLI, so area I waits on a one-time click by the owner in the board's settings menu, which this spike could not drive without taking over the screen.

Run on 10 December 2026 against the live Orca app. Paths below use `~` for the home folder. Throwaway workspaces were made from throwaway branches of this repo (`spike/throwaway-*`), held nothing of value, and are all removed (branches deleted, folders gone, card count back to 41).

## 1. Removal from outside a workspace

Each removal ran from a one-shot launchd job (`launchctl submit`), so the shell had no Orca chat, terminal or environment of its own, only `PATH`. Command, without `--force`:

    orca worktree rm --worktree path:<p> --delete-branch --json

### State (a): chat open and idle

The worktree was made with `orca worktree create --agent claude --surface chat --prompt "Reply with the single word ok and stop."`. The agent finished its turn. Just before the removal, `orca agent list --worktree path:<p> --json` reported (`result.agents`):

    [
      {
        "orcaSessionId": "4a37790b-9ae5-4100-b425-da0d884a4e02",
        "kind": "chat",
        "agent": "claude",
        "state": "done",
        "worktreeId": "0bd30d58-82cb-41c6-bb01-6aae9423bdcc::~/orca/workspaces/irama-skills/spike-throwaway-a",
        "workspace": "spike-throwaway-a",
        "repo": "irama-skills",
        "hostId": "local",
        "paneKey": "structured-agent-session-4a37790b-9ae5-4100-b425-da0d884a4e02:7db0c112-734c-4447-a8d4-4b534857dd8a",
        "title": "Reply with the single word ok and stop.",
        "lastAssistantMessage": "ok",
        "updatedAt": 1796895152587
      }
    ]

Result:

    {
      "id": "118f1a75-ade2-44b2-82c5-d3c4154d9499",
      "ok": true,
      "result": {
        "removed": true,
        "branchDeleted": true,
        "branchDeleteOutcome": "deleted"
      },
      "_meta": {
        "runtimeId": "2cb6688d-055a-4386-97de-429c9611a20b"
      }
    }
    exit=0

The card and the folder were both gone afterwards, the branch was deleted, and the card count was unchanged. Caveat: the agent list reports the session as `done`, so "idle" here means the turn had ended; the worktree was clean and the tip unchanged. The human gate (does state (a) need `--force`?) did not trigger.

### State (b): chat closed by the card's close action

The chat tab was closed in the Orca window (middle-click on the chat tab, whose control is named "Close tab"; the right-click menu needs the foreground). Just before the close the agent list showed one `done` chat, the same shape as above. After it, `orca agent list --worktree path:<p>` returned an empty list. Result of the same command:

    {
      "id": "8164ffad-4138-4131-86f3-c9af3d77a444",
      "ok": true,
      "result": {
        "removed": true,
        "branchDeleted": true,
        "branchDeleteOutcome": "deleted"
      },
      "_meta": {
        "runtimeId": "2cb6688d-055a-4386-97de-429c9611a20b"
      }
    }
    exit=0

Card and folder were gone and the branch was deleted.

### A path that no longer exists

Re-running the state (a) command after it had succeeded:

    {
      "id": "6fe334e6-e0ff-4c01-bf18-c86c4b266cb9",
      "ok": false,
      "error": {
        "code": "selector_not_found",
        "message": "selector_not_found",
        "data": {
          "selector": "path:~/orca/workspaces/irama-skills/spike-throwaway-a",
          "validSelectorForms": [
            "id:<repo-id>::<absolute-path>",
            "folder:<folder-id>",
            "path:<absolute-path>",
            "name:<display-name>",
            "branch:<branch>",
            "identity:<identity-key>",
            "issue:<number>",
            "current",
            "active"
          ],
          "suggestions": [],
          "nextSteps": [
            "No Orca workspace matched the worktree selector \"path:~/orca/workspaces/irama-skills/spike-throwaway-a\".",
            "Valid selector forms: id:<repo-id>::<absolute-path>, folder:<folder-id>, path:<absolute-path>, name:<display-name>, branch:<branch>, identity:<identity-key>, issue:<number>, current, active.",
            "List the exact values, folder workspaces included, with `orca worktree ps --json` (add `--environment <id>` for a workspace in another environment); a bare repository id is not a worktree id."
          ]
        }
      },
      "_meta": {
        "runtimeId": "2cb6688d-055a-4386-97de-429c9611a20b"
      }
    }
    exit=1

So the drain can treat `selector_not_found` (exit 1) as "already gone".

## 2. The worktree folder setting

Card count from `orca worktree list --json` (`result.totalCount`): **41 before, 41 after**, and the set of worktree ids was identical (compared in code). An existing card (`Open trashed notes`) still answered `orca worktree show`.

Steps (Settings screen only, driven with `orca-computer-use`; no database or settings file was touched): Settings, General, Workspaces, Workspace folder, field "Workspace directory". The first attempt with `set-value` showed the new text in the field but did not save (a new worktree still landed in the old folder). Clicking the field, selecting all, typing `~/LOCAL-DEV/orca-workspaces` (as an absolute path) and pressing Return saved it. Proof: a new throwaway worktree was created at `~/LOCAL-DEV/orca-workspaces/irama-skills/spike-throwaway-d`, where before the change new ones landed in `~/orca/workspaces/irama-skills/`. Existing worktrees stay in `~/orca/workspaces/`; only new ones move. The "Apply to" box stayed at "Client default". The setting was left at the new value. Three threads were working at the time.

## 3. Custom board column

No CLI route creates a column. `orca worktree set --workspace-status parked` is accepted and stored, but Orca warns and shows the card under In progress:

    Unknown workspace status "parked". The board will show this workspace under "In progress" (in-progress). Valid status ids: todo, in-progress, in-review, completed. The requested value was saved.

The Workspace board (sidebar toggle "Workspace board") has a "Workspace board settings" pop-up button, which probably holds column editing. Opening a pop-up menu needs the app in the foreground, which `orca-computer-use` refuses without the owner's agreement, and the Settings search for "column" finds nothing. So no column was created and no column id exists yet.

**Next for area I:** the owner opens the board, clicks "Workspace board settings", and adds a column named `parked`. Then `orca worktree set ... --workspace-status parked` stops warning, and the id is confirmed. Until then area I stops, as the spec says.

## Effect on later tickets

- Area C (removal queue): the drain may run `rm` without `--force` in both states; treat `selector_not_found` as done.
- Area I (parked column): blocked on the one-time column creation above.
- New worktrees now land in `~/LOCAL-DEV/orca-workspaces/<repo>/`. Code that assumes `~/orca/workspaces` must use `path` from `orca worktree list --json`.
