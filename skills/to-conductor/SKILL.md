---
name: to-conductor
description: Take a rough idea all the way to a paste-ready /conductor command — grill it into decisions, write the spec and ADR, run an adversarial plan review, cut the tickets, sequence them into runs, hand back the invocation. Also answers to /to-driver. Use when the user says "to conductor", "/to-conductor", "to driver", "/to-driver", "get this ready for driver", or wants an idea turned into buildable tickets end to end.
argument-hint: "the idea, feature or plan to take to tickets — e.g. `/to-conductor a /council page with three arguing personas`"
disable-model-invocation: false
---

# /to-conductor (also /to-driver)

The phase chain from `~/.claude/CLAUDE.md` § "How I work — phases", compressed into one verb:

    assess → (/wayfinder) → /grill-with-docs → spikes, mock-ups and prototypes → grill on what they showed
      → write-up → adversarial review → /to-tickets → sequence → /merge all → the /conductor command

**Everything that can be decided is decided here, before the programme starts.** The owner starts
/conductor and walks away; the programme then runs to the end without waiting for him, except for a
decision that genuinely could not be foreseen ("Decisions during the run", below).

It ends by **handing back** the `/conductor <programme-id>` invocation. It does **not** run it — a
programme is expensive and user-triggered, and that boundary is the point. `/to-driver` is the same
skill under its old name (its file is a stub that loads this one).

## One brief in, one command out

**The owner answers once, up front, and gets one `/conductor` command for everything they named.**
Never split the scope into "these can be tickets now, the rest later", and never ask a scope
question in chat. Every input the owner must give (scope calls, taste, budget, anything only they
can answer) goes into the step 2 brief, together with the assessment from step 1. After that brief,
the next thing the owner sees is the approval turn with the command.

Work that looks unready is made ready here, not inside the programme:

- **Decided but not specced:** write the spec, ADR, plan review and tickets now, in steps 3 to 6.
- **Needs the owner's taste** (a design choice, a layout, a research leg he must react to): build the
  spikes, mock-ups and prototypes now, in this planning thread, and put them in a grill brief
  (step 2b). He reacts while he is here, so no run ever waits on his taste.
- **Depends on code an earlier run builds** (the shape of Phase 2 depends on what Phase 1 turns out to
  be): end the programme at that run. Hand back the later phases as a handoff for a new
  `/to-conductor` once it lands, and say so in the approval turn. A **plan run** (a run that writes
  the spec and tickets for a later build run) is allowed only here, when the design can be settled
  by the code alone and needs no answer from the owner; say why in one line.

**A programme plans no human gates.** The gate mechanism stays for asks raised during a run.

## Decisions during the run

A decision nobody could foresee is taken by the run under the driver's confidence rule
(`skills/driver/SKILL.md`, "Decisions during a run"):

- **Confident** (inside the spec and ADRs, undone by a follow-up run, no money, credential, account
  or publishing, not a close call with high stakes): the run decides, records it, and the closing
  brief lists it under "Decided without you".
- **Not confident:** the run writes a short ask brief, blocks only that ticket, and finishes
  everything else. The loop sends the brief to Agent X straight away; the run resumes from the
  answer. Dependent runs wait; independent runs go on.

Write tickets so the second case is rare: every trap, choice and acceptance item the planning
settled goes into the ticket (step 6), so a worker never has to guess what the owner wanted.

## Explore before you coalesce — three optional front doors

Step 1 may conclude the idea is not ready to be grilled into a spec. Say so, name the door,
and run it before step 2 (`/prototype` runs after it) — a little more exploration up front is cheaper than tickets built
on an unproven design:

- **`/wayfinder`** — the work is huge and foggy, spanning many sessions. Wayfind first, then
  run `/to-conductor` per leg rather than trying to spec the whole thing at once.
- **`/prototype`** — the design is unproven. The order is always grill, then prototype, then
  tickets: run step 2 first, then build the crude end-to-end version that tests the grilled
  decisions, then write up. Skipping this on an unproven design is a flag, not a shortcut.
- **`/impeccable`** — there is a UI surface. Shape the interface before the prototype, so the
  prototype tests a considered design rather than the first one that occurred to you.

These run here, in planning, whenever they apply: say which and why in one line, and skip all three
only when the design is already settled. Their results go into the step 2b brief.

## This is a planner that stops at gates, not a fire-and-forget

It runs the verbs in order and **stops at every human gate**, exactly like `/flush`. Two gates are
non-negotiable, because automating them produces tickets built on unexamined assumptions, which is
worse than no tickets:

1. **The grilling.** Every question goes to the user in one brief, and the planning waits for it. Decisions are
   theirs; only *facts* are looked up.
2. **The ticket breakdown.** `/to-tickets`' own approval step runs in full, presented with the
   tickets already published and the final command beside them.

Do not "save the user time" by answering either gate yourself.

**The breakdown gate assumes approval and carries the FINAL `/conductor` command.** Before the
approval turn, publish the tickets (step 6), sequence them (step 7) and land the work (step 8), then present the tickets,
the runs, the dependency graph, the land order AND the paste-ready command with the real programme id. The user approves by pasting the command
and rejects by saying so. A command written with placeholders forces a second round trip whose
only content is the numbers, and that is the waste this removes (2026-10-02: a placeholder
`#LA-01` command was pasted as-is after approval).

- **Never show a provisional command.** No placeholder id in place of the programme id.
  If the tickets cannot be published or the programme cannot be created yet, say why and show no command at all.
- **The gate itself does not soften.** A rejection or a change to the breakdown means editing or
  closing the published issues to match, and re-presenting the corrected tickets with the corrected
  command. Closing a published issue is cheap. A wasted approval turn is not.
- This applies to every gate that is followed by a mechanical step. If the only thing standing
  between an approval and a finished artefact is work you could have done first, do it first and
  show it alongside the question.

## Claim the planning cycle — by topic, never the bare verb

Several `/to-conductor` threads can plan in one repo at once. The claim does not block anything; it
tells the dashboard and the other threads what this one is planning. The register is last claim
wins per key, so a bare `<repo>:to-conductor` key lets a second planning thread silently overwrite
the first and hide it. Key the claim to the topic:

```bash
common="$(git rev-parse --path-format=absolute --git-common-dir)"
REPO="$(basename "$([ "$(basename "$common")" = .git ] && dirname "$common" || echo "$common")")"
reg=<skill-dir>/../threads/assets/register.py
KEY="${REPO}:to-conductor:<topic-slug>"   # kebab-case, names the work: watch-dashboard, likelihood-round-v13
[ -f "$reg" ] && python3 "$reg" claim "$KEY" --note "<one line: what is being planned>"
```

- **Claim on pick-up**, in step 1, before the first question.
- **At every human gate**, sign off `waiting-on-user` with the gate in the note
  (`--note "grill Q3 of ~6"`, `"ticket breakdown awaiting approval"`), and claim `$KEY` again
  when the answer lands. Claiming again reopens the same key.
- **In step 9**, sign off `handed-off`, with the programme label in the note. From
  there, `/conductor` and the runs claim their own keys.
- **Stopping part-way**, with no command handed back, signs off `waiting-on-user` and says why.

## Process

### 1. Assess — show the working, don't judge silently

Before anything, say what is already decided and what is not:

    Decided already: A, B, C
    Still open: D, E (owner's call) and F, G (mine; I decide them in the write-up)

**Do not wait here.** The assessment goes at the top of the step 2 brief, beside the questions. The
scope is everything the owner named; split it into runs (step 7), never into "now" and "later". If
no question is the owner's, say so in one line and go straight to step 3. If the ask is one
sentence with no context, step 2 is not optional.

**Never claim there is enough context in order to skip the interview.** An unexamined assumption
survives all the way into a built feature.

### 2. Grill (`/grill-with-docs`)

Invoke the `grilling` skill, but deliver the questions as **one** brief (`mini-brief` for six or
fewer, otherwise `peakstate-brief`), never one at a time in chat. Each question carries a
recommended answer. Look up every fact in the repo rather than asking. Ask every question the owner
can answer now in this one brief, including the ones whose answer the programme only needs later,
and including whether to skip the ticket-breakdown review of plan runs. A follow-up round is allowed
for a question that an earlier answer created, and for **step 2b**: once the spikes, mock-ups and
prototypes exist, a second brief asks the owner to react to them (each with a recommended answer and
the screenshots or links inline). That second round replaces every mid-programme gate.

Track decisions as they land; do **not** write files mid-interview. Batch the writing into step 3
so the docs are coherent rather than a churn of half-decisions.

### 3. Write it up

Per the repo's conventions (`/setup-matt-pocock-skills`, or the global default: `CONTEXT.md` at
the repo root, ADRs in `docs/adr/`):

- **The spec** — the buildable document. Include an explicit **"what this does NOT include"**
  section; it is the cheapest way to stop a ticket agent inventing scope.
- **An ADR** for any decision a future reader would otherwise re-litigate, with the rejected
  alternatives and *why* they lost.
- **`CONTEXT.md`** — domain language. If it already has a section on this, **update it in place**
  rather than adding a second one.

Remember these are *outputs*. When a doc conflicts with what the user is asking for, the doc
drifted — never quote one back at them as their own remembered decision.

### 4. Adversarial plan review — before decomposition, not after

Run `/codex-plan-review` on the **spec**. This is the last moment changing the approach is free.

**If Codex is unavailable** — usage limit, auth, offline, or it dies mid-review — fall back to the
`adversarial-reviewer` subagent (Opus) and **say which one actually ran**, in one clause. A gate
that could not run is not a pass; a gate the fallback ran IS a pass. The fallback closes the gate:
never offer a later Codex re-run of it, and never list one under next steps.

Give the reviewer the repo paths for the primitives the spec builds on, and ask it to check the
spec **against the real code** — the highest-value findings are always "the function you are
planning around does not do what you think it does".

### 5. Fold the findings in

Verify each finding yourself before accepting it; reviewers are confidently wrong sometimes.

- **P0/P1** — fix the spec, and rewrite whole sections rather than patching a dozen places, or the
  document ends up incoherent.
- **A finding that changes the build order** (a prerequisite the spec assumed existed) becomes its
  own ticket, first in the run.
- Re-review only if a P0 changed the design's shape. Cap it. Reviewers find *something* every pass.

### 6. `/to-tickets`

Call the Skill tool with `to-tickets` (a private wrapper skill in the user's own config). It
loads the installed plugin's `mattpocock-skills:to-tickets` and follows it, so this step runs
without the user typing it. Never ask the user to run `/to-tickets` by hand.

Tracer bullets, each sized to one context window, in dependency order. Its approval step runs,
**optimistically**: publish the tickets first, then run steps 7 and 8, then present the published tickets,
the sequence and the final command together as the approval turn (see "The breakdown gate assumes approval").

Each ticket body carries: a link to the spec section, what to do, **the traps** (the specific
failure the reviewer found, in the ticket where it will bite), acceptance criteria, and its
dependencies. A ticket agent starts with no context — the trap has to be *in* the ticket, not in a
document it might read.

**A ticket with a UI surface carries its mockup, not a sentence about it.** The mockup is the
spec for how the thing looks, and one line of prose ("a dot per future on a year axis") describes
both the mockup and a page that looks nothing like it. So the ticket names the mockup file and
the section anchor, and if the mockup lives in another repo it says the full path from the
worker's own checkout. The ticket lists the mockup's visible elements as acceptance items
(headline treatment, picker form, chart marks, axes, labels, colours, captions, block order),
and its last acceptance item is a side-by-side screenshot of the build against the mockup with
every deviation listed and given a reason. A deviation with a reason is allowed. A silent one
is a defect. Measured 2026-09-18: a ten-ticket run named its mockup in one ticket, and the FIRE
page shipped with none of the mockup's visual structure while every numeric acceptance item
passed.

**A ticket that produces a brief, report or decision document carries two more acceptance
items, verbatim.** `/to-tickets` cannot be edited (it is a versioned plugin skill), so it
includes them because the prompt this step hands it says to: state that the two items below
are mandatory on every document-producing ticket, and repeat them word for word in that
prompt, not as a summary of them.

- "The first sentence states the call and its price; the reader does not have to compute the trade from numbers in different sections."
- "Every Recommended option survives the document's own disclosures; a gate passed at a tie is reported as a tie and is not recommended."

Both are reader checks, not author checks. The first fails when the verdict is assembled from
a table on page one and a cost on page four. The second fails when a document discloses a
result and still recommends the option the disclosure undercuts.

### 7. Sequence — group the tickets into runs and create the programme

A **programme** is the set of `/driver` runs this plan needs, with the order they wait on each
other and the order they land. Build it from the published tickets, never from memory.

- **Group** tickets into runs: one run per repo and per natural slice. A single run is a valid
  programme (it runs in one thread).
- **`depends_on`**: a run waits for another when they share files, when either adds a
  migration, or when the handoffs or tickets state an order. Give the reason in one line each.
- **`touches`**: the files and migrations each run edits. It is advisory (logged and shown,
  never enforced) and it feeds the dependency check above.
- **Human gates: none.** Questions were settled in steps 2 and 2b; a decision found during a run goes
  through the driver's confidence rule. Leave `gates` empty. (The field remains for old programmes.)
- **Work with no tickets yet** (see "One brief in, one command out"):
  - A **plan run** has one ticket: a markdown file you write now, holding the handoff path, the
    decisions from the step 2 brief, and the instruction to write the spec and ADR, run
    `/codex-plan-review` (or the `adversarial-reviewer` fallback), fold the findings in, and cut
    the tickets as markdown files into a **tracked** folder, `docs/plans/<slug>/issues/` (never
    `.scratch/`: a run's gitignored files die with its worktree). Each ticket carries the traps and
    acceptance items of step 6.
  - The **build run** that follows lists that folder as its one `tickets` entry and `depends_on`
    the plan run. The loop reads the folder's `*.md` files, sorted, when the build run starts;
    an empty folder raises a `needs` event and the run does not start.
  - Plan and build tickets that you write now are markdown files in the repo, committed
    and merged in step 8, so a run starting from the default branch has them.
- **`land_order`**: every run exactly once, each after its dependencies.
- Write the plan as `plan.json` (`label`, `runs` with `id`, `repo` (the **absolute path of the main checkout**; the validator
  refuses a relative one, because the launchd loop has no working folder), `default_ref`, `tickets`,
  `depends_on`, `touches`, `gate`; `gates`; `land_order`) in a scratch folder, then run:

      python3 <skill-dir>/../conductor/assets/programme.py init <programme-id> --from <plan.json>
      python3 <skill-dir>/../conductor/assets/programme.py validate <programme-id>

  `init` leaves the programme `planned`: the loop ignores it until `/conductor <programme-id>`
  activates it. **Never set `running` here.** If `validate` fails, fix the plan and run `init`
  again with a new id.
- Show the runs, the dependency graph (`run <- needs`) and the land order beside the tickets at the
  approval turn. A change to the breakdown means a **new programme id**: edit the plan, run `init` with the new id,
  and retire the old planned one with `programme.py set <old-id> programme stopped` (the loop ignores
  it). Never patch the programme, and `init` refuses a reused id.

### 8. Land the work on the default branch — before the command, not after

**A fresh thread starts from the default branch. Anything still sitting on a feature branch does
not exist for it.** Run `/merge all` first, then hand back the command.

**This is unconditional, and it is wider than the prerequisites.** Merge everything mergeable in
the repo, not only what you can name a dependency for. The thread that picks the command up sees
exactly one thing, the default branch, and whatever is not on it may as well not have been built.
Working out in advance which branches a ticket will turn out to need is guesswork, and the cost of
guessing wrong lands on a thread with no context to diagnose it.

This is the step that is easy to skip because everything looks fine from here: the branch is
green, the tickets are written, the command is ready. The thread that picks it up is the one that
finds out.

- **`/merge all`, gated as usual, never pushed unless that was asked for.** A ticket whose first act is "apply the migration the previous phase wrote" is
  a ticket that fails on a checkout where that migration was never merged.
- **A shared development database is a prerequisite too, and it is the one that bites.** Migrations
  living only on a branch are not in it, and a rebuild-from-empty by any other thread silently drops
  them — the replay can only apply what the default branch carries. Apply the merged migrations to
  the shared database, and verify by looking for the *objects or the function body hash*, not for a
  row in the migrations ledger: a hand-run replay applies files without recording rows, so that
  table answers "recorded", not "applied".
- **Where a branch genuinely cannot merge yet** — it is blocked, it is failing, the owner has
  not ruled — say so in the handback in one line, name the branch, and put "merge X first" as the
  first ticket of the run. Never leave the next thread to discover it.

Measured 2026-09-05: two agents built two migrations on two branches. The second rebuilt the shared
database from empty, which could not include the first's migration because it had never been merged.
The next full gate showed thirteen failures across four files, all of them pinning a function body
the database no longer carried. Nothing was wrong with the code, and finding that out cost three
full suite runs.

### 9. Hand back the command

**This IS the step 6 approval turn**: the tickets are published, the programme is created and validated, and the work is landed, so the
command carries real references the first time it is shown. Do not make the user ask for it a
second time, and never show a placeholder version of it.

The command is the programme id, one line, ready to paste. Name the work in the label of the
programme (`label` in the plan), and show the runs and their tickets beside it:

    /conductor council-mvp-20261216

- **Cross-repo** (tickets in a hub, code in an app — the fleet pattern): **full GitHub URLs**.
  Bare `#N` only resolves from inside the tracker repo.
- `/conductor <programme-id>` runs from any folder: the programme file records each run's repo.
- **Code in two or more repos: one programme, one command, pasted once.** Name each repo's
  folder and its tickets, the order, any wait (another run holding some of the tickets), and
  that the programme runs unattended: a run that meets a decision it is not confident to take
  asks through Agent X and waits, while independent runs go on. The programme holds one run per repo.
  Never hand back a launcher script, Terminal windows, a second command for later, or an overseer
  prompt: each one is another window for the user to keep track of.
- **State what was merged in step 8**, so the next thread knows what its checkout already carries.
  Name the branches, and name anything left unmerged with the reason.

**End with a done bubble carrying the command, never with an ask.** Nothing in this thread waits on
the user's answer, so do not ask whether they started the run. When the Agent X tracker is installed
(`~/.claude/bin/xagent-ask` exists), run it plain, not in the background (it exits at once):

    ~/.claude/bin/xagent-ask --done --note "<label>: tickets ready" --copy "<the /conductor command>"

Its Copy button copies the command alone, and its thread button brings the user back here. The bubble
mirrors the thread, never replaces it: **the reply always carries the same command in its one fenced
block**, with the folder it runs from in prose beside it, whether or not the bubble posted. A dismissed
bubble is gone, and the thread is how the user finds the command again (2026-11-27: a reply that said
"the bubble carries it" left the command nowhere in the thread).

Sign off the planning claim: `python3 "$reg" sign-off "$KEY" --status handed-off --note "<label>"`.

Then stop. **Never run `/conductor` or `/driver` yourself.**

## Report

Close with: which gates ran and which were skipped (and why), **which reviewer actually ran**, the
findings that changed the plan, **what was merged down so the next thread can start**, the ticket
set, and the command (in its one fenced block in the reply, mirrored by the done bubble).
