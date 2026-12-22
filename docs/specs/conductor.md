# Spec: the conductor (/to-conductor, /conductor) and the warden rename

Status: agreed 16 December 2026 from the owner's answers to the conductor grilling brief (seven questions; six took the recommended road, Q7 chose to solve markdown-tracker claims now). Revised the same day after two adversarial plan reviews (Codex, verdict RETHINK: 3 P0, 6 P1, 3 P2; then `adversarial-reviewer` on the revision, verdict GO-WITH-CHANGES: 0 P0, 3 P1, 5 P2). The decisions log at the end says what each finding changed. Decision record: [ADR 0003](../adr/0003-conductor-is-a-script.md).

## The problem

A job that needs more than one `/driver` run is sequenced by hand today. The owner opens one thread per run, works out which run waits on which, lands each one with `/merge`, prunes, and starts the next wave. Three things go wrong:

- **Dependencies are remembered, not recorded.** A run that edits the same component as another, or adds a migration the other needs, must wait. Nothing holds that fact except the owner's head.
- **Waiting is expensive if a model does it.** A thread that watches runs for hours re-sends its whole context on every wake, and the prompt cache expires between wakes.
- **Markdown-tracker repos run one `/driver` at a time.** Claim state lives in tracked ticket files, so a second run either dirties the shared checkout or hides its claim on a private branch (`~/.claude/docs/driver-parallel-spec.md`, "Local markdown trackers").

## Terms

- **Conductor:** the new tool. `/conductor` reads a programme and runs it. After this work, the word means nothing else.
- **Warden:** the cross-thread register, `skills/threads/assets/register.py`, renamed from "the conductor". Advisory claims and declines only. The command stays `/threads` and the file stays `register.py`.
- **Programme:** one job's plan in a file: its runs, the tickets in each run, the dependencies, the human gates and the land order.
- **Run:** one `/driver` run, as today: tickets built and landed on `driver/<run-id>` in the run's own worktree.
- **Attempt:** one supervised headless session doing one step for a programme: a run, a landing, an exception, or the close-out. Every attempt has an id and a durable record.
- **Supervisor:** `attempt.py`, the small wrapper that starts and watches every attempt. It writes the attempt record before and after the `claude -p` process it owns.
- **Loop:** the conductor's launchd-ticked script. It reads files and decides which attempt to start next. It never calls a model itself.
- **Wave:** the set of runs whose prerequisites have all landed at a given moment. Computed each tick, never stored.
- **Human gate:** a programme step that waits for the owner's answer to a brief. Planning plans none
  (`/to-conductor` settles every question up front); the loop creates one at run time for each **ask**.
- **Ask:** a decision a run met that fails the driver's confidence test. The run writes a brief to
  `<run-dir>/asks/<name>.html`, blocks that ticket and finishes the rest; the loop turns it into an
  attended gate before the run, delivers it at once, and resumes the run when it is answered. A
  confident call comes back as a `DECIDED:` finding, listed in the closing brief.

## Decisions (from the brief)

| # | Decision |
|---|---|
| Q1 | `/to-conductor` and `/to-driver` are two names for one planning skill. Both do the same thing. |
| Q2 | A one-run programme with no human gate runs in the `/conductor` thread, with no loop. Two or more runs, or any human gate, start the loop. |
| Q3 | `/driver` gets a background mode, started by `claude -p`. |
| Q4 | The loop is its own script and launchd job. It copies the jobs poller's lock, watchdog and detached-run patterns; it does not extend `poll.sh`. |
| Q5 | `/threads` and `register.py` keep their names. The word "conductor" becomes "warden" in live text. |
| Q6 | The pilot is the four Nav explore handoffs of 16 December 2026, planned by one `/to-conductor` run. |
| Q7 | Markdown-tracker repos get parallel runs: claim state moves out of tracked files (area C). |

## Thresholds (set by the planner, change here)

| Setting | Value |
|---|---|
| Loop tick | 60 s (launchd `StartInterval 60`; a tick that finds the loop lock held exits at once) |
| Heartbeat | the supervisor touches `<attempt>.heartbeat` every 60 s while its process group lives |
| Stalled attempt | no heartbeat for 5 min (the supervisor is gone). A live process is never stalled; only the hard cap stops it. Background `/driver` also writes a journal `note` every 15 min so `/conductor status` shows progress |
| Hard cap | 8 h wall clock per run attempt, 45 min per landing, exception or close-out attempt. Gate listeners have no cap (`brief-deliver`'s own 12 h timeout applies) |
| Exception attempts | at most 2 per run per event kind, for every kind (`stall`, `land-failed`, `needs`, `needs-judgement`, `gate-expired`); the third stops the run `blocked` for the closing brief. A `gate-answered` event has no run, so it counts its own tries: the third holds the gate's `before` runs for the owner |
| Concurrency | at most 3 live `/driver` runs per machine and 2 per repo, counting every live `<repo>:driver:` warden key and every live jobs-poller run record, not only the programme's own |
| Landing wait | `driver_state.py land --wait 1800` (seconds) |

## The build, by area

### A. Spikes (first ticket, before anything builds on them)

The design rests on three facts nobody has tested. Record the results in `docs/specs/conductor-spike.md` (no absolute home paths). If a spike fails, stop and write the brief: the design changes.

1. **Headless `/driver`.** In a throwaway repo, one trivial ticket. From a shell started by launchd, run `claude -p "/driver <ticket>" --session-id <uuid> --permission-mode auto --permission-prompts none` (the jobs poller's invocation, `poll.sh` ~line 213). Record: where it stopped (expected: the grouping menu, which area B removes); whether worker `Agent` calls, `EnterWorktree`, the Stop hook's WIP commit and the session-budget hook behaved; whether the SessionStart hook registered the session in the warden; any blocked prompt, verbatim. Measure the session's token cost.
2. **Headless `/merge` from the run worktree.** `/merge` merges the current branch only (`skills/merge/SKILL.md` line 12), and its squash step runs `git switch <branch>`, which git refuses in the main checkout while the branch is checked out in the run worktree. So start `claude -p "/merge"` with the run worktree as its working directory. Record whether its review gate, squash and `land` ran, the post-merge default-branch SHA, and the token cost. Also confirm that the `--disallowedTools` list (area E.4) blocks a test `git -C <dir> push`.
3. **The one-run path in a thread.** `/driver` has `disable-model-invocation: true`, so `/conductor` cannot call it through the Skill tool. Test the private `to-tickets` wrapper's pattern: `/conductor` reads `skills/driver/SKILL.md` and follows it in its own thread. Record whether the run completes as an interactive `/driver` does.

### B. `/driver --background <run-dir>`

The conductor prepares a run dir holding `programme-run.json`: the ticket list, the grouping already chosen, the repo, the gate command, the programme id and the attempt id. With `--background`:

- Skip the grouping menu (step 2). The programme's approval at `/to-conductor` is that choice. The skill says so in one line beside the menu.
- Skip the hourly Telegram watcher. Write a journal `note` every 15 min instead (a background shell, as the watcher is today), so progress is visible during a long worker call.
- **Fresh or resume is decided by `state.json`, not by the run dir existing.** Today `/driver` treats any named run dir as a resume (`skills/driver/SKILL.md` lines 116–117), and the conductor pre-creates the dir. Background mode branches: no `state.json` → `init`, integration branch and worktree as a fresh run; `state.json` present → the existing resume and reconcile path. The loop rewrites `attempt` in `programme-run.json` before every attempt, so `finished.json` carries the current attempt id.
- Everything else is unchanged: per-ticket review, `land` onto `driver/<run-id>`, the end-of-run full suite, tracker write-back, stop at the integration branch.
- **A finish marker.** The last step, before `unlock`, writes `<run-dir>/finished.json`: `{attempt, status: ready-to-merge | blocked, branch, tip, blocked_tickets[], findings[], needs, ts}`. `findings[]` carries review findings the run deferred (leftovers). `needs` holds the question the run would have asked interactively; background mode never asks.
- **Lock ownership under `claude -p`.** `driver_state.py`'s `_owner_pid()` matches only a process whose command holds `native-binary` (line ~189), so a plain `claude` CLI gets `pid: null`, and a null-pid lock can be removed by anyone. Fix: match plain `claude` as `register.py`'s `claude_pid()` does, and also accept an explicit `DRIVER_OWNER_PID` plus a lock token from the supervisor. `unlock` requires the token when the lock has one.

### C. Markdown-tracker claims out of tracked files

Today a markdown-tracker ticket's `status:` line is both the claim and the record. Split them:

- **The claim is a lease** in an untracked file shared by every worktree: `<git-common-dir>/driver-claims.json`, written only through new `driver_state.py claim-tickets` / `release-tickets` subcommands under the same `fcntl.flock` that `land` uses.
- **A run claims its whole ticket set in one call**, all or none. Each lease records `{ticket, run_id, run_dir, branch, token, ts}`.
- **Leases take their own lock**, `<git-common-dir>/driver-claims.lock`, never `land`'s, so a claim never waits for a gate.
- **The lease outlives the process.** `/driver` unlocks while its branch is only `ready-to-merge`, so a lease tied to the run lock would free the tickets before the branch lands. A lease is released only when its run is landed (the programme's `landed_sha`, or for a run outside a programme, `/merge`'s release call after it lands), or by `release-tickets --abandon <run-id>` from an operator or an exception attempt.
- **The record** (`status:` in the ticket file) changes only on the integration branch, in the commit that lands the ticket, so it reaches `main` with the code.
- `/driver`'s markdown-tracker check reads the leases. The "one run at a time" rule for markdown trackers is deleted from `skills/driver/SKILL.md`, and the limitation paragraph in `~/.claude/docs/driver-parallel-spec.md` is rewritten to say how it was solved.
- Selftest: two concurrent `claim-tickets` calls on overlapping sets, exactly one wins and the other gets nothing; a lease survives `unlock`; a landed branch's lease is released; the shared checkout stays clean after a full fixture run.
- Nav uses GitHub Issues, so the pilot does not need area C. Area C is built and checked by its own fixture, and does not block the pilot.

### D. The programme file

One directory per programme at `~/.claude/state/programmes/<programme-id>/` (machine-local, outside any repo, because a programme can span repos). `programme.json` is written only through `programme.py` (stdlib, beside the loop), under `flock`, temp-then-rename, with a `rev` counter that every write increments and every event carries.

```
{
  "id": "20261216T1200-nav-explore-ab12", "rev": 41,
  "label": "Nav explore: merge, board, search, visioning",
  "status": "running | paused | done | stopped",
  "runs": [{
    "id": "merge-projects",
    "repo": "<absolute path of the repo's main checkout>",
    "tickets": ["https://github.com/<org>/<repo>/issues/301"],
    "depends_on": [], "touches": ["src/components/ProjectLightbox.tsx", "data/supabase/migrations/"],
    "gate": "<the repo's land gate command>",
    "status": "waiting | running | finished | landing | landed | blocked",
    "run_dir": null, "branch": null, "landed_sha": null,
    "attempts": {"run": [], "land": [], "exception": {"stall": 0, "land-failed": 0, "needs": 0, "needs-judgement": 0, "gate-expired": 0}}
  }],
  "gates": [{"id": "visioning-prototype", "after": ["search-round-2"], "before": ["visioning-build"],
             "brief": "<absolute path>", "status": "waiting | delivering | delivered | answered | failed",
             "tries": 0}],
  "events": [{"id": 7, "rev": 38, "kind": "red-gate", "run": "session-board",
              "status": "pending | running | decided", "attempt": null}],
  "land_order": ["merge-projects", "search-round-2", "session-board", "visioning-build"]
}
```

- `touches` is advisory. It is logged and shown in the brief, and it feeds `/to-conductor`'s dependency check. It is never enforced.
- `programme.py validate` rejects a cycle, an unknown id, a `land_order` that breaks `depends_on`, and a gate whose `after`/`before` names an unknown run.
- `events.ndjson` beside it is the audit log, append-only, each line carrying the `rev` it produced. On start, the loop reconciles: an event line with a `rev` above the file's `rev` is a torn write and is replayed.

### E. Attempts and the supervisor

Every model session the conductor starts is an attempt, and every attempt goes through `attempt.py`:

1. The loop writes the attempt record into the programme first, status `spawning`, with a fresh attempt id and the run dir. Only then does it start the supervisor.
2. The supervisor compare-and-sets the attempt from `spawning` to `running` under the programme `flock`, and exits at once if it is no longer `spawning` (the loop marked it `lost`). It records its own `{pid, pid_start_time}` (the supervisor's, which owns the process group) and the `session_id`. In its own process group it starts `claude -p` with a fresh `--session-id`, sends its stdout and stderr to `<programme-dir>/attempts/<attempt-id>.log`, touches the heartbeat every 60 s, enforces the hard cap (TERM, then KILL after 30 s, by process group), and on exit writes the exit code and status `exited`.
3. A restarted loop finds a `spawning` attempt with no supervisor record older than 2 min and marks it `lost`; it never starts a second attempt for the same step while one is `spawning` or `running`. A `running` attempt whose pid and start time no longer match a live process is `lost`. PIDs are always checked with their start time, so a reused PID is never mistaken for the attempt.
4. **Permissions.** The supervisor runs `claude -p` with `--permission-mode auto --permission-prompts none` and a `--disallowedTools` list on the command line, as `poll.sh` does (~line 227). Not a settings file: in `-p` mode a settings file that fails validation is silently ignored. The list covers `git push` and `git -C * push`, `gh pr merge`, `supabase db push`, `npx supabase db push`, `./scripts/supa db push`, `psql`, `node scripts/db/*`, `vercel`, and, for exception and close-out attempts, `driver_state.py land` and the `push`, `merge`, `flush` and `ship` skills. Landing attempts keep `land` and `merge`. Every attempt kind but close-out also denies `xagent-ask` and `brief-deliver`, because a headless ask comes back answered (spike C4). Every kind is allowed `deliver-link` (`--allowedTools "Bash(*deliver-link *)"`), a wrapper beside the loop that runs `xagent-ask --link <abs path> --note <line>` and passes no other flag, once per path (ledger `<programme-dir>/deliveries/posted.json`). A headless attempt, a background `/driver` run included, may deliver a finished file but never ask. The event packet's paths are validated to sit inside the programme dir or the run dir before the session starts. Prompt text is never the only restraint. Spike A.2 proves the list takes effect.
5. **The warden.** The loop and the supervisor are not sessions, so they claim nothing. Each headless session registers itself through the SessionStart hook and claims its own key, as `/driver` and `/merge` already do (`<repo>:driver:<run-id>`, `<repo>:merge`). The warden shows the programme's work as those keys; `/conductor status` shows the programme itself.

### F. The loop

`skills/conductor/assets/loop.py`, stdlib only, run by a launchd agent installed by `install-loop.sh` (the shape of `install-poller.sh`: `RunAtLoad`, `AbandonProcessGroup`, `StartInterval 60`). One tick:

1. Take `~/.claude/state/programmes/.loop.lock` (mkdir lock with a PID file and stale-PID takeover, as `poll.sh` ~lines 420–440). Held → exit.
2. For each programme with status `running`, in this order:
   - **Settle attempts.** Apply E.3. An exited run attempt with `finished.json` whose `attempt` matches → run `finished`. An exited or lost run attempt with no matching marker → `stall` event, except an API error: when the attempt log's last JSON object has `terminal_reason: "api_error"` and the attempt's own `session_id`, and the run has used fewer than 2 `api_retries`, the loop settles the attempt, adds 1 to `api_retries`, stores `resume_session_id` and sets the run `waiting`, in one write. The next run attempt consumes and clears the id in its start write, runs `claude --resume <id>` (no `--session-id`, no `--fork-session`) and records that id as its `session_id`. The third API error stalls. API retries are not exception sessions.
   - **Land.** Take the first run in `land_order` that is `finished` with `ready-to-merge`, whose `depends_on` are all `landed`, and that has no live landing attempt. Start a landing attempt: `claude -p "/merge"` with the run worktree as its working directory (spike A.2). `/merge` brings its own readiness check, squash, Codex review with the fallback, `land` on the combined tree and its `<repo>:merge` warden claim, so `/push` finds the review it requires. The squash rewrites the branch tip, so `finished.json`'s `tip` is not the landed commit. When the attempt exits, the loop reads the live refs: the default branch moved and the branch's current tip is its ancestor → store the default branch's SHA as `landed_sha`, then `landed`, then remove the run worktree, `driver/<run-id>` and every `ticket/*-<run-id>` worktree and branch (the ticket branches are found by name, not from `state.json`, and only when the run id has the generated shape and is unique for the repo across programmes; every existing safety check still applies); otherwise raise a `land-failed` event that points at the attempt's log. At most one landing attempt per repo at a time.
   - **Start.** Every `waiting` run whose `depends_on` are all `landed`, and whose `before` gates are `answered`, starts within the concurrency caps: create the run dir and `programme-run.json`, then a run attempt `claude -p "/driver --background <run-dir>"` from the repo's main checkout. A `stall` event's `resume` decision starts a new run attempt on the same run dir.
   - **Gates.** A gate whose `after` runs are all `landed` is delivered by `brief-deliver <brief>` under the supervisor, with no model and no hard cap: `brief-deliver` is a listener that holds the answer endpoint for up to 12 hours. Status `delivering`, then `delivered` once the listener process is alive 30 s later (an Agent X record, matched by `path`, is shown in the brief but is not required: `brief-deliver` writes one only when Agent X runs). A listener that dies within 30 s → retry, at most 3 tries, then `failed` and the guarded run is `blocked`. A delivered gate is `answered` when `<stem>.responses.json` beside the brief (`gate.html` → `gate.responses.json`) exists and is newer than the delivery. Only that file counts. A background-task notice is never an answer. **A listener that exits with no answer file** (the 12 h timeout, an overnight gate) raises a `gate-expired` event and the gate is delivered again, which posts a fresh bubble; the counter caps how many times.
   - **Gate answered.** An answer is read before it releases anything. The write that marks a planned gate `answered` also raises a `gate-answered` event (no run; the gate id on the event), and the gate's `before` runs do not start until that event is decided (area G). A runtime ask raises none: its own run reads the answer when it resumes. A run the decision `hold`s stays `waiting` with one `held` reason per gate, each shown by `/conductor status`, and starts only when no hold is left. `programme.py release <programme-id> <run-id>` releases every hold on the run, and `--gate <gate-id>` releases only that gate's. A held run is not stuck, so the close-out waits for it. While the answer file does not parse as a JSON object, the event stays `pending` and the loop logs it each tick: no attempt decides it blind, so the `before` runs keep waiting.
   - **Exceptions.** One `pending` event per programme at a time becomes an exception attempt (area G). Others wait.
   - **Dependants of a blocked run** stay `waiting`. Independent runs go on.
   - **Done.** Every run `landed` or `blocked`, no live attempt → close-out (area H), once: the close-out is itself an event with the same pending/running/decided state, so a tick cannot start it twice.
3. At a wave boundary (a run lands or blocks), post one Agent X link bubble: `xagent-ask --link <programme dir> --note "<label>: 2/4 landed"`.

The loop holds no model context. It reads `programme.json`, `state.json`, `journal.ndjson`, `finished.json`, attempt records and process tables only.

### G. Exception attempts

On an exception event (`stall`, `land-failed`, a `blocked` run with `needs`, or a finding marked `needs-judgement` in `findings[]`), the loop writes a packet to `<programme-dir>/events/<id>.json`: programme summary (ids, statuses, land order), the one event, the paths to read (run dir, merge report, land log) and the allowed decisions. It starts `claude -p "/conductor --event <packet>"` as an attempt, and sets the event `running`.

Allowed decisions, each written through `programme.py decide <event-id> <decision>`:

- `resume`: start a new run attempt on the same run dir (a crash mid-ticket).
- `retry-land`: after a fix committed on the run's integration branch, set the run back to `finished`.
- `block <reason>`: the run is `blocked`; dependants wait.
- `leftover <text> --to <run-id> | --to closing`: a finding becomes a ticket in a later run or a closing-brief line.
- `reorder`: edit `depends_on` / `land_order` (validated).
- `abandon-leases <run-id>`: release a markdown-tracker run's leases (area C).

A `gate-answered` event offers three other decisions instead. Its packet carries the gate, the answers (the `<stem>.responses.json` content, inline, because the brief sits outside the allowed paths) and a `deliveries` folder in the programme dir.

- `deliver <abs path> --note <line>`: an answer asks for an artefact on the owner's side. The attempt builds it under `deliveries/`, posts it with `deliver-link`, then records it. `programme.py` refuses a path the wrapper's ledger does not hold.
- `hold <run-id> <reason>`: an answer defers a decision a `waiting` run needs. The run does not start until it is released.
- `proceed`: closes the event; the gate's runs start as before, except a held one. `deliver` and `hold` leave the event `running`, so they combine, and `proceed` comes last. An attempt that exits before `proceed` is retried; the wrapper never posts a path twice (a ledger per path, and a keyed Agent X bubble so a retry after a crash replaces the bubble instead of adding one).

The session never lands onto the default branch itself, never pushes, never applies a migration anywhere (area E's deny rules enforce this). An exit with no `decide` call leaves the event `pending` with its attempt counted; past the cap the run is `blocked`.

### H. Close-out

1. For each `landed` run, confirm `landed_sha` is on the repo's local default branch (stored before the prune, so the check never depends on a deleted branch).
2. One close-out attempt builds the closing brief (`peakstate-brief`) at `<programme-dir>/closing.html`: what landed (with SHAs), what blocked and why, every leftover with `--to closing`, and every migration file that landed on local `main` in this programme, named per repo, with the `/push` per repo as an option. It delivers the brief as a closing note (no listener: nothing in the programme waits on its answer), posts one done bubble per repo with that repo's `/push` as the copy command and the repo named in the note, and sets the programme `done`.
3. No warden signal for pending migrations: `/push` does not read one, and its own migration gate (step 2) already applies them before pushing.

### I. `/to-conductor` (and `/to-driver`)

`skills/to-conductor/SKILL.md` is the planning skill. `skills/to-driver/SKILL.md` becomes a stub that loads it and follows it (the private `to-tickets` wrapper is the pattern). The skill is today's `/to-driver` with these changes:

- **New step between tickets and landing: sequence.** Group tickets into runs; set `depends_on` from shared files, migrations and the handoffs' stated order; set `touches`; place human gates; write `land_order`; create the programme through `programme.py init` and run `validate`. The breakdown approval turn shows the runs, the dependency graph and the land order beside the tickets.
- **Step 8 hands back `/conductor <programme-id>`**, one command, from any folder. The "code in two or more repos" bullet changes: one programme, not one `/driver` per repo.
- The heading "This is a conductor, not a fire-and-forget" is renamed (the word is taken).

### J. `/conductor`

`skills/conductor/SKILL.md`, user-invoked (`disable-model-invocation: true`; a `claude -p` prompt that starts with the command still invokes it). Three entry forms:

- `/conductor <programme-id>`: validate. One run and no gate: read `skills/driver/SKILL.md` and follow it in this thread, then land by reading and following `skills/merge/SKILL.md` (spike A.3 decides whether this works; if it does not, the one-run programme goes through the loop like any other). Otherwise install or kick the loop, post one bubble naming the programme, and end the thread.
- `/conductor --event <packet>`: the exception and close-out entry (areas G and H). Never typed by the owner.
- `/conductor status [<programme-id>]`: print the programme table from the file.

### K. The warden rename

Change "conductor" to "warden" in live text: `skills/threads/SKILL.md`, `skills/jobs/SKILL.md`, `skills/jobs/assets/poll.sh` (comment), `skills/cleanup/*` (including the user-facing strings in `make_brief.py`, `monthly_tidy.py`, `discover.py`, `ship.py` and their tests), `skills/flush/SKILL.md`, `skills/app-icons/SKILL.md`, `docs/specs/cleanup.md`, `docs/specs/dev-hygiene.md`, and under `~/.claude`: `CLAUDE.md`, `docs/brief-delivery.md`, `docs/response-format.md`, `docs/driver-parallel-spec.md`. Read each hit for meaning; a test asserting a string changes with it. Leave history alone: `docs/plans/**` briefs and rounds files, `claude-md-archive-*`, `.scratch/driver-runs/**`. Add "the warden" to `/threads`' trigger phrases and drop "the conductor". The `~/.claude` edits are private config, not committed to `irama-skills`. This area has no dependency on the others and can land first.

## Checks (pre-registered)

The fixture programme lives in `skills/conductor/fixtures/` and runs against a throwaway repo the test script creates, never a real one. Model sessions in fixtures are a stub `claude` on `PATH` that writes the expected `finished.json`, merge result or decision, so the loop's logic is tested without model cost. Spike A and the pilot cover the model half.

| Scenario | Expected | Threshold |
|---|---|---|
| Programme of one ticket | Runs in the thread, lands through the merge skill | at most 3 tool calls over plain `/driver` + `/merge` |
| Two independent runs | Both start in the same tick; both land; the second landing gates the combined tree | the second land log's base includes the first `landed_sha` |
| Run B depends on A | B starts only after A is `landed` | B's start event `rev` is above A's landed event `rev` |
| A run's landing gate goes red | One exception attempt; after the cap the run is `blocked`; independent runs go on; dependants wait; closing brief names it | |
| Human gate | Pauses, delivers, resumes only when the answer file appears | a background notice alone never resumes it |
| Gate answered, nothing asked for | `gate-answered` decided `proceed` before the guarded run starts | the decided event's `rev` is below the run's start `rev` |
| Gate answer asks for an artefact | `deliver` builds and posts it, then `proceed` | one link bubble across retried attempts, no ask |
| Gate answer defers a decision | `hold` keeps the run `waiting` and the close-out back until `release` | no run attempt before the release |
| Gate answered after the listener expired | `gate-expired`, delivered again, answer through the new listener resumes it | one fresh bubble per expiry |
| One ticket's worker runs 3 h | No `stall` event; the run finishes | 0 exception attempts |
| Gate listener dies at start | 3 tries, then `failed`, the guarded run `blocked`, named in the closing brief | |
| Loop killed between `spawning` and supervisor start | Restart marks the attempt `lost` and starts exactly one new attempt | zero duplicate live attempts for one step |
| Supervisor killed mid-run | Heartbeat stops; `stall` event; `resume` continues from the run dir | no landed ticket re-built |
| Two ticks race one pending event | One exception attempt | exactly 1 |
| Concurrent `/push` in another thread | The landing moves `main` during the push's build | `/push` step 4 detects the move and stops; nothing reaches the remote untested |
| Two runs in one markdown-tracker repo | Both run; leases outlive `unlock`; shared checkout clean at the end | `git status --porcelain` empty in the main checkout |
| Leftover review finding | Becomes a later-run ticket or a closing-brief line | every `findings[]` item appears in one of the two |
| No exceptions, N runs | Model sessions = N run attempts + N landing attempts + 1 per answered planned gate + 1 close-out | no other session |

**Counter-metric for the cost check:** the number of runs that end `blocked` with no exception attempt ever started. If the loop saves sessions by blocking without trying, this rises.

## What this does NOT include

- No push, no migration applied anywhere, no deploy. The conductor ends at local `main`.
- No cross-machine programmes. One machine, one loop.
- No enforcement of `touches`. Advisory only.
- No Orca dependency. The loop never calls `orca`.
- No change to the jobs poller or the jobs hub, beyond reading its run records for the concurrency cap.
- No rename of `/threads` or `register.py`, and no edits to historical briefs or run artefacts.
- No UI. Progress is the warden, Agent X bubbles and `/conductor status`.
- No planning by the loop. `depends_on` and `land_order` change only through `/to-conductor` or an exception attempt's `decide`.
- No port allocation. Dev servers keep `/localhost`'s rotation; the concurrency cap of 3 keeps runs within its three ports.

## Pilot

After the fixture checks pass: one `/to-conductor` run in Nav over the four handoffs in `docs/plans/nav-h-explore/` (H1 merge projects, H2 session board, H3 search round two, H4 visioning cascade). Known dependency: the session board waits for merge projects (both edit `ProjectLightbox` and add migrations). The pilot passes when every run is on local `main` or named in the closing brief, with one closing brief delivered.

## Decisions log (adversarial plan review, 16 December 2026)

| Finding | Accepted? | Change |
|---|---|---|
| P0-1 raw `land` skips `/merge`'s review, which `/push` requires; no shipping lock | Yes | Landing is a headless `/merge` attempt (area F). Costs one session per run; buys the full merge contract and its warden verb claim. |
| P0-2 no durable attempt or event state; double starts | Yes | Attempts with ids and a supervisor (area E); events with pending/running/decided; `rev` counter. |
| P0-3 markdown claims freed at `unlock`, before landing; partial ticket sets | Yes | Leases outlive the process, released on ancestry; whole-set claim (area C). Kept Q7's road rather than the reviewer's "serialise in the pilot": the pilot is GitHub-tracked, so area C does not block it. |
| P1-1 `_owner_pid()` misses plain `claude` | Yes, verified at `driver_state.py` ~line 189 | Area B fix with an explicit owner pid and token. |
| P1-2 the loop cannot hold warden claims | Yes | The loop claims nothing; each headless session claims its own key (area E.5). |
| P1-3 `--wait` needs a number; exit codes 6, 7 unhandled | Yes, verified at ~line 1045 | `--wait 1800`; the loop no longer calls `land` itself, so `/merge` handles the exit codes. |
| P1-4 no resume; a dead process stalls at once; 4 h cap kills healthy runs | Yes | `resume` decision; heartbeat plus journal-inactivity stall; 8 h hard cap. |
| P1-5 `/driver` and `/merge` cannot be called by the model in-thread | Yes, `/driver` verified (`disable-model-invocation: true`) | Read-and-follow pattern, proven by spike A.3, with the loop as the fallback. |
| P1-6 exception limits were prompt text only | Yes | Deny rules in the supervisor's settings, validated packet paths, PID start-time checks (area E.4). |
| P2-1 caps ignore other launchers | Yes | Caps count every live `<repo>:driver:` key and jobs-poller run record. Port allocation out of scope. |
| P2-2 gate marked delivered before it is | Yes | `delivering` until the Agent X record exists; 3 tries, then `failed`. |
| P2-3 `migrations-pending` nothing reads; prune before ancestry | Yes | Signal dropped; `landed_sha` stored before the prune. |

**Second pass** (`adversarial-reviewer`, Opus, verdict GO-WITH-CHANGES: 0 P0, 3 P1, 5 P2; all verified against the code and accepted):

| Finding | Change |
|---|---|
| P1-1 `/merge` takes no branch argument; its squash `git switch` fails in the main checkout | Landing attempt runs `/merge` from the run worktree; ancestry read from live refs after the squash; attempt logs (spike A.2, area F). |
| P1-2 `brief-deliver` is a 12 h listener; an overnight answer finds a dead port | No cap on gate listeners; `gate-expired` re-delivers; delivered = listener alive; answer file is `<stem>.responses.json`. |
| P1-3 the journal is silent during a long worker call, so healthy runs read as stalled | A live process is never stalled; background mode writes a 15-min journal note; `resume` never starts over a live pid. |
| P2-1 `<repo>:merge` and `<repo>:push` are separate keys | Check reworded: `/push` step 4 detects the move and stops. |
| P2-2 a pre-created run dir takes the resume path | Fresh or resume decided by `state.json`; `attempt` rewritten before every attempt. |
| P2-3 settings-file deny rules drop silently in `-p`; forms missed | `--disallowedTools` on the command line, wider list, `land` and the shipping skills denied to exception attempts. |
| P2-4 counters missed event kinds | Counters for every kind. |
| P2-5 the closing brief's listener dies with its session | Closing note plus one done bubble per repo with its `/push`. |
| P0-2 gaps: late supervisor; whose pid | Supervisor CAS `spawning` → `running`; it records its own pid. |
| P0-3 gaps: shared flock; leases keyed by a pruned branch | Own lock file; release on `landed_sha`. |
