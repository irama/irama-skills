---
name: merge
description: Merge shipped feature branch(es) down onto the default branch locally — no migrations, no push. "/merge" merges the current branch; "/merge all" merges every feature branch oldest-first. Use when the user says "merge", "merge down", "merge to main", "merge all", or invokes /merge. (Formerly /flatten.)
---

Merge feature branch(es) onto the default branch **locally**. `/merge` does NOT apply migrations and does NOT push — those are `/push`. Merging locally first gives you a checkpoint: land the branches, inspect `main`, then `/push` to deploy when ready. See `~/.claude/docs/multithread-workflow.md`.

> Four-verb flow: `/commit` (each worktree) → **`/merge` / `/merge all`** (here) → `/push` (deploy) → `/prune` (clean up). `/merge` replaces the old `/flatten`.

## Scope

- **`/merge`** — merge **the current branch** (the branch of the cwd/worktree you invoked from) onto the default branch.
- **`/merge all`** — merge **every** feature branch, oldest-committed first, in each repo the job touched (this thread plus any thread earlier in its handoff chain). Never in a repo the job did not touch. The flush skill defines the scope. Run from one coordinator thread after the others have each run `/commit`.

## Preconditions

- Confirm repo + remote (`git rev-parse --show-toplevel`, `git remote get-url origin`).
- The coordinator may itself be in a worktree — merge operates on the shared repo's refs, not the cwd's tree.

## Claim the verb before the first gate, sign it off at the end

Other threads cannot see this run, and the merges are minutes long once the review gate runs. Claim it by name so
`/threads` shows what this thread is doing, and so another thread's shipping verb
is refused while it is in flight:

```bash
reg=<skill-dir>/../threads/assets/register.py
[ -f "$reg" ] && python3 "$reg" claim --verb merge --note "<what you are merging>"
```

Held → say who holds it and stop; do not work around it. The `threads` skill is a
sibling of this one in the same skills root; if it is not installed the guard makes
both lines a no-op and this skill behaves exactly as it did before.

The last thing this skill does, after the report, is release it:

```bash
[ -f "$reg" ] && python3 "$reg" sign-off --verb merge --status done
```

**Stopped part-way? Sign off anyway, with what actually happened** — `--status blocked` if something outside this thread stopped it, `--status incomplete` if it simply did not finish. Both are honest; a claim left open is not. `blocked` keeps the key held, so nobody else ships a half-merged repo.

The `PreToolUse` gate claims `<repo>:merge` on the bare git command too, but only
for the seconds that command runs. This claim covers the whole verb, which is the
window that matters.

## Steps

1. `git fetch --all --prune`. For `/merge all`, enumerate candidates: `git worktree list` and `git branch --list 'feature/*'` (plus any other non-default branches). For `/merge`, the single candidate is the current branch.
2. **Readiness check — do not stash anyone's work.** For each candidate worktree, `git -C <path> status --porcelain`. If any has **uncommitted** changes, report "thread at `<path>` (`<branch>`) has not shipped yet — run `/commit` there first" and **STOP**. Nothing merges until every contributing branch is clean. (Offer to list exactly which threads are outstanding.)
3. `git switch <default-branch>` (in the main checkout) and `git pull --ff-only`. Leave the checkout clean and on `<default-branch>`: step 4c detaches it, lands, and returns it there.
4. **Merge one branch at a time, oldest-committed first** (a single branch for `/merge`):
   a) **Squash the WIP auto-commits first.** The `Stop` hook peppers each branch with `chore: wip auto-commit (...)` commits — collapse them into one clean commit before merging so `main`'s history stays readable:
      - `base=$(git merge-base <branch> <default-branch>)`
      - Capture context for the message: `git log --oneline "$base..<branch>"` (note the non-wip subjects and the overall diff).
      - Only squash if the branch has >1 commit or any `wip auto-commit` commit. Then: `git switch <branch> && git reset --soft "$base" && git commit -m "<clean Conventional-Commits message>"` — author the message from the captured context + `git diff --stat "$base" HEAD` (describe the real change, drop the WIP noise). End it with the `Co-Authored-By` trailer.
      - This rewrites only the local feature branch (auto-commits are never pushed), so no force-push is needed. `git branch --merged` still works afterward → `/prune`'s guard stays valid (this is why we squash-on-branch, NOT `git merge --squash`).
   b) **Review the branch BEFORE it lands, never after.** Capture `pre=$(git rev-parse <default-branch>)`. In a repo with `stryker.config.mjs`, run the mutation check in the next paragraph now. Only then run the step-5 Codex review with `--base "$pre"`, and fix any finding on the branch. A review that runs after the merge can only ask you to back code out of `<default-branch>`, which is the failure this order removes.

      **The mutation check, if the repo has `stryker.config.mjs`** (a pilot, report-only: its score never blocks a merge). It runs first so the review sees its fixes, and the review reads every `Stryker disable` comment it added: a disabled mutant that some test could tell apart is a finding. On the branch, run `~/.claude/scripts/mutate-diff --base "$pre"`. It mutates only the lines the branch changed, takes a heavy-job slot, prints at most 10 survivors (file, line, mutator, replacement, `[NoCoverage]`), and appends a row to the pilot log. Give every printed survivor one fix, the first that fits: (i) sharpen an assertion in a test that already runs the line; (ii) if the line is `[NoCoverage]`, add the one test it needs; (iii) only if no test could tell the mutant apart, add `// Stryker disable next-line <Mutator>: <reason>` above the line. Commit the fixes on the branch, run `mutate-diff` once more to confirm them, and say in the report how many survivors were killed by a sharpened assertion, by a new test, and by a disable comment. Then log the counts: `~/.claude/scripts/mutate-diff --base "$pre" --outcome S,N,D,G`, with G = S + N. G is a count, not a judgement: any survivor a test change kills is a real gap. Log `0,0,0,0` only when nothing survived. A `driver/*` branch already ran the check per ticket, so skip it there. A Stryker error (non-zero exit) is reported and the merge goes on.
   c) **Land it with the transactional primitive. Never `git switch <default-branch> && git merge`.**

      ```
      python3 <skill-dir>/../driver/driver_state.py land \
        --work "$(git rev-parse --show-toplevel)" --target "<default-branch>" \
        --source "<branch>" --wait 1800 \
        --gate "npm run typecheck && npm test"
      ```

      It merges on a detached HEAD, runs the gate there, and moves `<default-branch>` only when the gate is green **and** the branch has not moved since the gate ran. Exit codes: **0** landed (it prints the commit), **3** conflict (resolve per the playbook below; never force or discard), **4** gate red — `<default-branch>` is untouched, fix on the branch and re-run, **5** another thread landed during the gate, so re-run and let the gate see the new base, **6** an uncommitted file in the checkout holding `<default-branch>` would be overwritten by the landing (unrelated dirty files are fine: the merge and gate run in a temporary worktree), or `<default-branch>` is checked out in more than one worktree.

      **After landing a `driver/<run-id>` branch, free the run's markdown-tracker leases** (a no-op in a repo with none). Capture the branch tip **before** `land` runs, `tip=$(git rev-parse "driver/<run-id>")`, then after it lands:

      ```
      python3 <skill-dir>/../driver/driver_state.py release-tickets --repo . \
        --run-id "<run-id>" --landed "$tip" --target "<default-branch>"
      ```

      It frees the leases only when the run's pre-landing tip is an ancestor of `<default-branch>`, so a refusal (exit 1) means the run's work did not land. Report it and leave the leases. Never pass `$(git rev-parse <default-branch>)` as `--landed`: that is always on `<default-branch>`, so the check could never refuse.
   d) **What goes in `--gate`:** typecheck + tests (`npm run typecheck && npm test`, or the repo equivalent), per merged branch. Gating each merge separately is what isolates a bad branch.

      **Drop the gate to a bare `true` ONLY when both hold: (i) the merge is a true fast-forward** — `git merge-base --is-ancestor <default-branch> <branch>` is true, so the merged tree is byte-identical to the branch tip — **and (ii) that tip was gated by a real `/commit` pass** (typecheck + tests + lint green on that exact tree). Then the gate would validate the same tree twice, and every gate command is a full-context API request (§ Session length is the cost driver).

      **Otherwise run it — and that includes the common case.** A `--no-ff` merge onto a `<default-branch>` that other branches have already landed on produces a **new tree that nothing has ever validated**: both sides can be independently green and still conflict semantically. Also always run it for `/merge all`, for any hand-resolved conflict, and whenever the tip's gate is unknown or was skipped. Note the `Stop` hook commits `--no-verify`, so a branch of pure WIP auto-commits is **ungated** — condition (ii) fails and the gate is mandatory.
   e) **If the branch touched UI/render code and the repo has a browser/e2e tier** (Playwright, Cypress), add it to `--gate` too — a green unit suite will NOT catch a white-screen render crash (Rules-of-Hooks / React #310, bad context read, effect throw); only a real browser mount does. Red → the landing refuses and `<default-branch>` never saw it.
5. **Codex review gate (second-model axis — runs here, not at `/push`).** These are the rules step 4b runs by, on the branch, **before** it lands. Every `codex exec review` call below runs through `codex-review-env` instead of calling `codex-auto`/`codex-as`. It is a thin exec wrapper beside them on PATH that reads `~/.config/models-route/review.env` per call and inserts its model/effort after the `exec review` words. A missing `review.env`, or one with no `REVIEW_MODEL`, leaves every call below byte-identical to calling `codex-auto`/`codex-as` directly. No `codex-review-env` on PATH? Call `codex-auto` exactly as before, with no routing flags; the review then runs on the default model.

   **Quota discipline first** (2026-07-18: a review loop burned ~5 full-diff passes in one merge):
   - **Skip if already reviewed.** If a full-diff Codex review of (essentially) this same diff already ran this session — e.g. a user-invoked `/codex-review --base <default-branch>` just before merging — do NOT re-review the whole diff; reuse those findings and only review what changed since (see re-run scoping below).
   - **Scope the first pass to THIS thread's work, not all unpushed main.** Capture `pre=$(git rev-parse <default-branch>)` BEFORE merging, then review with `--base "$pre"`. `--base origin/<default-branch>` re-reviews every other thread's already-merged (and possibly already-reviewed) work on each pass — that's how one merge burns multi-hundred-KB passes and surfaces out-of-thread findings. Use `origin/<default-branch>` only for `/merge all`, where the whole set is genuinely new.
   - **One lens by default.** Run a single default review: `codex-review-env codex-auto exec review --base "$pre"`. Add the second account as a **security lens** (`codex-review-env codex-as <other> exec review --base "$pre"`) ONLY when the diff touches auth, payments/money, data deletion, or externally-reachable input handling. (Note: `codex exec review` cannot combine a scope flag with prompt text — scope-only.) Trivial/docs-only diff → skip and say so.
   - **Diff contains a brief or report** (a rendered brief html, a `docs/plans/` document, or a
     `.md` with a brief id in its front matter) → the reviewer also answers three questions about
     that document: does its top state what the body proves, is any `Recommended` option
     consistent with the document's own disclosures, and does every decision question state cost,
     benefit and likelihood in its own text. A failure on any of the three is a **P2** finding.
     `codex exec review` takes a scope flag *or* prompt text, never both, so ask these as a
     second, prompt-only pass naming the document, or put them in the `adversarial-reviewer`
     prompt when that reviewer is the one running.
   - Findings are advisory, not a hard block — but a real correctness/security/data-loss finding means **STOP and ask** before the change can be pushed.

   **Re-run after fixing findings — but only when severity warrants, and scope the re-run to the FIX, not the branch.**
   - **Severity gate:** re-run Codex only if the pass found a **P1 / security / data-loss** issue (the fix to a serious bug is new, unreviewed code, frequently wrong in a new way — 2026-07-17: five consecutive passes, five real defects, each in the previous fix). A pass whose findings are **all P2/minor** (focus handling, copy, layout nits): fix them, verify with the repo's own gates (typecheck/tests/lint), and stop — no Codex re-run. Codex reliably finds *something* every pass; without this gate the loop never converges (2026-07-18: rounds 3–4 of a 5-round loop surfaced only escalating focus-management nits).
   - **Scoping:** re-run as `codex-review-env codex-auto exec review --commit <fix-sha>` (or `--base <sha-of-last-reviewed-state>`), so Codex reads only the delta.
   - **A third round of fixes on the same function stops and re-opens the approach.** The cap
     above bounds the loop; this says what to do when it keeps producing real findings. One
     content-tidying helper went five rounds, every round finding a genuine defect in the
     previous round's fix, and round five was structural — let callers declare their format
     rather than guessing it — which could have been round two. Repeated defects in one small
     function are evidence about the design, not about care. Say the approach is the suspect
     and put the structural alternative on the table before writing another patch.
   - **Cap the loop at two re-runs**; anything still open after that gets recorded as KNOWN ITEMS in the report (and on a money/security path, that's the signal to remove the half-built thing, not to guess again). Record the final reviewed `main` SHA in the report so `/push` can skip its own gate when the SHA is unchanged.
   - **Record the review where a machine can read it, not only in the report.** A verdict that lives in a chat message is gone the moment the thread ends, so nothing downstream can tell reviewed work from unreviewed. Append one line per completed review, naming the reviewer that actually ran:

         printf '{"repo":"%s","sha":"%s","reviewer":"%s","result":"%s","ran_at":"%s"}\n' \
           "$(basename "$(git rev-parse --show-toplevel)")" "$(git rev-parse HEAD)" \
           "codex" "pass" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
           >> "$HOME/.claude/cache/review-results.jsonl"

     Name `adversarial-reviewer` as the reviewer when Codex could not run, so the degraded gate stays visible afterwards. Never write a row for a review that did not finish: a missing row reads as not reviewed, which is correct, while a wrong row claims a gate that never ran.
   - **Out-of-scope findings** (code another thread merged, outside this branch's diff): report them as KNOWN ITEMS for `/push`, don't fix them in this thread and don't let them drive re-runs.

   **If Codex cannot run** (usage limit — it's on a ChatGPT subscription and this happens for days at a time — auth failure, offline, or a Codex error), fall back to the **`adversarial-reviewer`** subagent (Opus). Report **which reviewer actually ran** — never imply the Codex gate passed when it did not run. A completed fallback review closes the gate: record the reviewer's name in the row, do not call it degraded, do not carry it forward for `/push` to re-check, and never offer a later Codex re-run of it.
6. **Do NOT push, do NOT apply migrations, do NOT clean up worktrees.** When the merges are in, green, and reviewed, tell the user: `main` is staged locally — run **`/push`** to apply migrations + production-build + deploy, then **`/prune`** to remove merged worktrees.

7. **If what you just merged is NOT safe to deploy on its own, say so loudly in the report.** Local `main` is shared ground: any thread that runs `/push` drains everything sitting on it, not just its own work. So a knowingly-undeployable intermediate state — phase 2 of a 5-phase package-manager migration, an expand step whose contract half hasn't landed, a schema change awaiting its code — is parked where someone else can ship it. (2026-08-02: pre-cutover pnpm phases 1–3 were merged locally and correctly not pushed; an unrelated thread's `/push` carried them to prod and the deploy failed.) Lead the report with **"`main` is NOT deployable until \<the thing\> lands"** so the user and every other thread know before anyone reaches for `/push`.

## Conflict playbook

Parallel threads usually touch disjoint files → clean auto-merge (~80%). The predictable snags:

- **Migration number clash** — two branches both add `097_*.sql`: renumber the later one; verify it still applies. (Timestamped names `YYYYMMDDTHHMM_*.sql` avoid this project-wide.) Note: migrations are only *applied* in `/push`; here you only resolve the file conflict.
- **Lockfile / package.json** — never hand-merge: take the union of dependency changes in `package.json`, delete the conflicted lockfile, rerun `npm install`.
- **Shared hub files** (route index, `PROJECT_SPEC.md`, registries) — genuine semantic merges; merge by hand, and rely on the per-merge test run (step 4d) to catch a bad merge — a hand-resolved merge never qualifies for 4d's skip, so that run is mandatory here.

## Report

End with: branches merged, tests/e2e result after each, the Codex review verdict (or which fallback reviewer ran), any conflicts resolved, and the reminder that `main` is local-only until `/push`.
