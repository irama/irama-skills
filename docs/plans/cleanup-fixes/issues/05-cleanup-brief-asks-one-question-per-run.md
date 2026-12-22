# 05: The /cleanup brief asks one question per run

**Spec:** [docs/specs/cleanup-fixes.md, section 5](../../../specs/cleanup-fixes.md). ADR 0004, decision 5. Approved question style: round two of the 22 December 2026 cleanup run, saved on this machine as `~/.claude/cleanup/2026-12-22-0733/runs.md` (read it; do not copy it into the repo).

**What to build:** every Abandoned worktree that belongs to a driver or conductor run is shown under one question for that run, in the owner's three-line format, with run-level options and defaults; `apply.py` carries out the answer once per run.

**Blocked by:** 02 (run matching and `run_id_of`).

**Status:** done

## What to do

- `skills/cleanup/make_brief.py` `build_rows()`: group Abandoned worktrees by run (ticket 02's matching; a stand-alone driver run groups by `run_id_of(branch)`). Each group becomes one **run row** with key `run-<repo-slug>-<run_id>`, a `members` list (the existing per-worktree rows, kept for deletion safety and listing), and **one** row-writer prompt for the whole run. A worktree with no run keeps its own row.
- Each run question shows, in this order:
  - `Run mission: <what the run set out to do>` (programme label, or the driver run's ticket titles)
  - `Status: <keyword> - <detail>.` where keyword is one of `STATUSES`
  - `Why it stopped: <reason>.` (conductor: `blocked_reason` or the last event's detail)
- Status of a run = its least finished member. Members holding unique files or tracked changes are listed by name under the question.
- Options in this order, offered when they apply: `Merge and push`, `Resume` (a handoff exists, or the run is a conductor run), `Delete` (landed run or idempotent job), `Investigate`, `Park`. The `Investigate` label is added to the option constants here; ticket 06 makes it do something (until then `apply.py` reports it as unsupported, through the existing `UNSUPPORTED` route).
- Default: `Resume, complete the work, and flush all` for an unlanded run; `Delete all` for a landed run. Park is never the default unless the row writer says the owner is coming back.
- Finished runs go into the consolidated `bulk-finished` question. Each line: one status for the whole run (for example `Finished -> Pushed`), and the why reads `All work complete`.
- `skills/cleanup/apply.py`: resolve a run row once. Delete and Park fan out to each member through the existing per-worktree safety path (secret files kept, tip tagged). Resume, Merge and push, and Investigate are executed once for the run, never per member.
- Update `skills/cleanup/SKILL.md` and `docs/specs/cleanup.md` (brief format section) to describe run rows.

## Traps

- Codex: today bulk resolution applies each member's own recommendation and `apply_all()` acts per worktree. A run Resume done that way would launch 16 threads. Test the once-per-run rule explicitly.
- Round-two rendering (answered rows becoming `Your Qn answer`) must still work for run rows; `results` are keyed by row key.
- Answers saved before this change (per-worktree keys) must still resolve: do not break `read_answer`/`OLD_LABELS` compatibility.
- The weekly scheduled run uses the same code; a crash in grouping must fall back to per-worktree rows, not fail the brief.

## Acceptance

- [ ] `test_make_brief.py`: a fixture with one run of 16 Abandoned worktrees renders exactly 1 question for it, with the three lines in order and `Resume, complete the work, and flush all` as the default.
- [ ] A landed run renders with `Delete all` as its default; a finished run appears as one line in the consolidated question with `All work complete`.
- [ ] Option order test: Merge and push, Resume, Delete, Investigate, Park (only those that apply).
- [ ] `test_apply.py`: a run row answered Resume calls the launcher once; answered Delete runs the per-worktree delete for each member; answered `none` touches nothing.
- [ ] Rendering the 22 December 2026 discovery as a sanitised fixture (repo and path names replaced, no `/Users/` paths) yields under 15 questions; record the count in the ticket's closing notes. If the fixture is too large for the repo, measure with a script against `~/.claude/cleanup/2026-12-22-0733/discover.json` and report the number instead of committing it.
- [ ] The first sentence of the rendered brief states the call and its price; the reader does not have to compute the trade from numbers in different sections.
- [ ] Every Recommended option survives the document's own disclosures; a gate passed at a tie is reported as a tie and is not recommended.
- [ ] Gate (the programme's land gate, run from the repo root): `bash scripts/test.sh skills/conductor/assets -q && for f in skills/cleanup/test_*.py skills/jobs/assets/test_sweep_done.py; do python3 "$f" >/dev/null || { echo "FAIL $f"; exit 1; }; done` passes. The cleanup and jobs tests are plain self-check scripts (run one as `python3 skills/cleanup/test_discover.py`); pytest cannot collect `skills/cleanup` because those scripts call `sys.exit` on import. New cleanup tests follow the same script style.

## Closing notes

- Question count for the 22 December 2026 discovery, measured by a script against the saved `discover.json` (not committed): **10 questions** with facts-only defaults (1 Finished question, 4 push, 4 thread worktrees, 1 run). 116 Abandoned worktrees became 46 rows: 20 run rows covering 90 worktrees, 19 of them in the Finished question.
- Replaying that morning's own per-worktree answers (written in the old Park-default style) gives 22 questions, because those answers override the new defaults on the 26 non-run rows whose keys still match. Run rows have no saved answers.
- Review fix: the build added a Delete default for a never-moved `job/*` worktree. Spec section 5 lists "idempotent job" only as a case where Delete is offered, and its Default line names runs only, so the rule was reverted. Those rows keep the Park default, which raises the question count above the 10 measured here.
