---
name: conductor
description: Run a programme (several /driver runs, their dependencies, human gates and land order) from one command, handle one exception event, or close the programme out with one brief. Use when the user says "conductor", "run the programme", or invokes /conductor with a programme id, or /conductor status. The loop starts the --event and --close-out forms; the owner never types them.
argument-hint: "`<programme-id>` to run a programme, `status [<programme-id>]` for the table, `--event <packet>` (exception attempt) or `--close-out <packet>` (close-out attempt), both started by the loop"
disable-model-invocation: true
---

# /conductor

A programme is one job's plan in a file: its runs, their dependencies, the human gates and the land order. Terms and rules: `docs/specs/conductor.md` and `docs/adr/0003-conductor-is-a-script.md`. The loop (`<skill-dir>/assets/loop.py`) decides and starts every attempt; this skill is the owner's entry point and the two headless entries the loop starts.

`<skill-dir>` is the folder this skill loads from. Scripts: `programme.py` (the file), `conduct.py` (routing, status, close-out helpers), `loop.py`, `install-loop.sh`, all under `<skill-dir>/assets/`.

Read the form from the prompt, then follow only that section.

| Prompt | Section |
|---|---|
| `<programme-id>` | Start |
| `status [<programme-id>]` | Status |
| `--event <packet>` | Exception attempt |
| `--close-out <packet>` | Close-out |

## Start: `/conductor <programme-id>`

1. Run `python3 <skill-dir>/assets/conduct.py route <programme-id>`. This validates the programme and prints JSON. On a `planned` programme (what `programme.py init` leaves) it also activates the programme in one write: `running` for the loop, or `solo` when this thread runs the one run, and the loop never starts a `planned` or `solo` programme. A non-zero exit means the programme is invalid or is not `planned`, `running` or `solo`: print the lines it gave and stop.
2. If `mode` is `solo` (one run, no gate), run it in this thread. This is two tool calls over a plain `/driver` and `/merge`: `route` above and `solo-done` below.
   a) Read `<skill-dir>/../driver/SKILL.md` and follow it with the run's `tickets` as its argument, in interactive mode (this thread has a person). Use the run's `gate` as the land gate when it is set.
   b) When the run reaches `ready-to-merge`, read `<skill-dir>/../merge/SKILL.md` and follow it. It does not push.
   c) Read the landed commit on the default branch (`git rev-parse <default_ref>` in the run's repo) and run `python3 <skill-dir>/assets/conduct.py solo-done <programme-id> --sha <that sha>`. The programme becomes `done`.
   d) Report in the normal reply format. A solo programme has no closing brief: the driver and merge summaries are the report, and the next step is `/push` in the named repo.
3. If `mode` is `loop`, hand over to the loop and end the thread:
   a) If `launchctl list` shows no `conductor-loop` job, run `bash <skill-dir>/assets/install-loop.sh`. It loads one launchd agent, which ticks every 60 s.
   b) Run `python3 <skill-dir>/assets/loop.py` once, so the first wave starts now and not in a minute.
   c) Post one Agent X link bubble that names the programme: `~/.claude/bin/xagent-ask --link <programme directory> --note "<label>: <n> runs, <m> gates, started"`. Run it plain, not in the background.
   d) Reply with the programme label, the run table (`conduct.py status <programme-id>`), and one line: the loop runs on its own and a closing brief will arrive in Agent X when every run has landed or blocked. Do not wait. Do not ask whether the owner saw the bubble.

## Status: `/conductor status [<programme-id>]`

Run `python3 <skill-dir>/assets/conduct.py status [<programme-id>]` and show its output. With no id it prints one line per programme. With an id it prints the programme table (runs, status, dependencies, landed commit, exceptions, gates, open events, leftovers). A run held by a gate answer shows one line per hold (the gate, its reason and the release command). Read only; change nothing.

When the owner asks to release a held run, run `python3 <skill-dir>/assets/programme.py release <programme-id> <run-id>`. That releases every hold on the run. To release one gate's hold only, add `--gate <gate-id>`. The loop starts the run on its next tick once no hold is left.

## Exception attempt: `--event <packet>`

The loop starts this headless, with nobody to ask. If the packet's event kind is `close-out`, go to Close-out.

**Never land onto the default branch. Never push. Never apply a migration, anywhere.** The attempt's deny list enforces this; do not try to work round it. Never ask: never call `xagent-ask`, `brief-deliver` or `AskUserQuestion` (a headless ask comes back answered, spike C4). To deliver a finished file to the owner, run `<skill-dir>/assets/deliver-link <absolute path> --note "<one line>"`. It posts one link bubble, once per path, and passes no other flag.

1. Read the packet (a JSON file). It holds the programme summary, the one `event`, `paths` to read (the run dir, the land log) and `decisions`, the only decisions this event offers.
2. Read the files in `paths` that bear on the event. Read the run's `finished.json`, the journal tail and the land log. Do not read more than the decision needs.
3. Choose exactly one decision from `decisions`. Do not pick one the packet does not list: the file refuses it.

| Decision | Choose it when |
|---|---|
| `resume` | A run stopped part-way (a crash, a stall) and its run dir still holds good work. |
| `retry-land` | The landing failed, you committed a fix on the run's integration branch inside the run's work worktree, and the gate now passes there. |
| `block <reason>` | The run cannot go on without a person. State the reason a reader with no context can act on. |
| `leftover <text> --to <run-id or closing>` | A finding is real work for a later run, or a line for the closing brief. Do this alongside the main decision when a run is `landed`. On a `stall` or `needs` event whose run is still `running`, a leftover never closes the event: record it, then choose `resume`, `block`, `reorder` or `abandon-leases`. |
| `reorder` | The dependencies or the land order are wrong. Give the new values. |
| `abandon-leases <run-id>` | A markdown-tracker run died holding leases. |

A run attempt that dies on a Claude API error (timeout, overload) raises no `stall`: the loop resumes the same session up to twice per run (`api_retries`), then stalls as usual.

A `gate-answered` event comes with the gate (`gate`) and the owner's answers (`answers`) in the packet. The gate's runs wait until you decide it. Read every answer first, then decide:

| Decision | Choose it when |
|---|---|
| `deliver <path> --note <line>` | An answer asks for an artefact on the owner's side ("send me a handoff for Claude Design"). Build it in the packet's `paths.deliveries` folder, post it with `deliver-link` (the packet's `deliver_link`), then record it. Refused for a path `deliver-link` has not posted. |
| `hold <run-id> <reason>` | An answer defers a decision that run needs ("let it work this out"). The run does not start until the owner runs `programme.py release`. Each gate holds a run separately, so another gate's hold on the same run stays until it is released too. The reason says what he must decide. |
| `proceed` | Always last. It closes the event and the gate's runs start, except a held one. Alone when nothing in the answers asks for an artefact or defers a decision. |

`deliver` and `hold` leave the event open, so they combine: record each, then `proceed`. An attempt that exits before `proceed` is retried, and `deliver-link` posts nothing twice. Answers that cannot be read hold the event back: no attempt starts until the answer file parses. Past the cap the gate's runs are held for the owner.

4. Write it: `python3 <skill-dir>/assets/programme.py decide <programme-id> <event-id> <decision> [args]`. The ids come from the packet. A refusal means the packet was out of date: read the message, choose again once, and if it refuses again stop with no decision.
5. Exit. Exiting with no `decide` leaves the event pending with this attempt counted, and past the cap the run is blocked. When unsure, `block` with an honest reason is better than a guess.

## Close-out attempt: `--close-out <packet>`

The loop starts this headless when every run has landed or blocked. It builds one closing brief and posts the done bubbles. Same limits as above: no push, no migration, no run of any `/push`, `/merge`, `/prune` or `/flush`.

1. Read the packet: `landed`, `blocked`, `waiting_on_blocked`, `leftovers`, `push` (per repo, with `allowed`), and `closing` (the brief path).
2. Run `python3 <skill-dir>/assets/conduct.py note <packet>`. It re-checks that every `landed_sha` is on its repo's local default branch (a failed check removes that repo's `/push`), then writes `closing.md` beside `closing`, in the closing-note format of `<skill-dir>/../prune/closing-template.md`. Read it. Add context the script cannot know (a blocked run's real cause, from its run dir), without changing the lead.
3. Hold the note to two reader checks, and fix it if either fails:
   a) The first sentence under `# Closing` states the call and its price (which repos to push, how many runs and migration files go with it, what stays out). A reader must not add numbers from two sections to see the trade.
   b) Every `(Recommended)` option survives the note's own disclosures. A repo with no review record, a landing not on the default branch, or a gate that passed at a tie gets no `(Recommended)`; a tie is reported as a tie.
4. Build and deliver the note as a closing note, with no listener: build `closing.md` straight into the closings folder with `node <skill-dir>/../peakstate-brief/assets/build-brief.mjs <closing.md path> ~/.claude/closings/<yyyy-mm-dd>-<programme-id>.html` (the input is the markdown file `conduct.py note` printed, the output is the html), and start `~/.claude/bin/brief-deliver <that html>` as a background command (the folder makes Agent X show a "Thread done" bubble). Nothing waits on its answer, so send no reply when it stops.
5. Run `python3 <skill-dir>/assets/conduct.py finish <packet>`. It posts one `xagent-ask --done` bubble per repo (the `--note` names the repo and its folder, `--copy` is `/push`; a repo with no clearance gets a bubble without a command and its reason) and then records `close-out-done`, which sets the programme `done`. A non-zero exit means a bubble failed and nothing was decided: run it once more, then stop.
6. Reply with the closing state. The reply mirrors the bubbles: for each repo, the repo name, and `/push` in its own fenced block with "run in <repo>" beside it. Never offer a `/push` the packet marks not allowed.

## Rules that hold for every form

- A command for the owner goes through Agent X as a done bubble, and the reply carries the same command in one fenced block with the repo named. Never ask whether he ran it.
- `/push` is the only verb that touches production. This skill never runs it.
- The programme file changes only through `programme.py` and `conduct.py`. Never edit `programme.json` by hand.
- Australian spelling, no em dashes, plain language.
