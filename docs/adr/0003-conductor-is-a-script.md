# ADR 0003: the conductor is a background script, and a model runs only on exceptions

Status: accepted, 16 December 2026. Spec: [the conductor](../specs/conductor.md).

## Context

A job of several `/driver` runs, with dependencies between them, is sequenced by hand. Automating it means something must wait for hours while runs build, then land them in order. Session cost grows with requests times accumulated context, so a model thread that does the waiting is the most expensive way to wait: each wake re-sends everything so far, and the prompt cache often expires between wakes.

## Decision

1. **A stdlib script, ticked by launchd every 60 s, owns the programme.** It reads files (`programme.json`, each run's `state.json`, `journal.ndjson`, `finished.json`) and decides the next step: start ready runs, land in dependency order, prune, deliver gate briefs. It never calls a model itself.
2. **Every model session is a short, supervised attempt.** A run is one headless `/driver --background` session; a landing is one headless `/merge` session, so the full merge contract (review, `land` on the combined tree, the shipping-verb claim that `/push` relies on) is reused rather than reimplemented. An exception (a red gate, a conflict, a stall, a question from a run, a finding that needs judgement) is one more session with a compact event packet, which writes its decision through `programme.py` and exits. A supervisor records each attempt before and after its process, so a crash never starts a step twice. Cost is bounded per step and never accumulates.
3. **`/driver` gains a background mode** so the loop can start a run with `claude -p`. The programme's approval in `/to-conductor` replaces the grouping menu.
4. **The loop is its own script**, copying the jobs poller's lock and watchdog patterns rather than extending `poll.sh`.
5. **One planning skill under two names.** `/to-conductor` and `/to-driver` load the same skill.
6. **The old register is renamed the warden**, so "conductor" names one thing.
7. **Markdown-tracker claims move to an untracked shared file**, so those repos get parallel runs too.

## Rejected alternatives

- **A long-lived conductor thread.** Quadratic cost, cache misses on every wake, and the owner's thread is tied up.
- **Orca workers via the `orchestration` skill.** Needs the Orca app running and a model coordinator, which is the long-lived thread again.
- **Runs as jobs-hub jobs, reusing the poller.** The poller's lanes allow one run per repo, and the pilot is four runs in one repo. It also ties the conductor to the hub's availability.
- **The loop calling `driver_state.py land` directly.** Skips `/merge`'s review, which `/push` requires, and its shipping-verb claim, so a concurrent `/push` could build one tree and push another. Found by the plan review.
- **Generalising `poll.sh`.** A pluggable work source threads through a working 1,000-line production script. A fix to the shared patterns is cheaper to copy than the refactor is to make safe.
- **Retiring `/to-driver`.** Breaks every old handoff and habit for no gain; an alias costs one stub file.
- **Serialising markdown-tracker repos.** Chosen against by the owner: the limitation is solvable by separating the claim (untracked, shared) from the record (tracked, landed with the code).
