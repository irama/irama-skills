#!/usr/bin/env python3
"""PreToolUse(*): stop a tool call that would bury a report already written this turn.

Orca folds any assistant text that a tool call follows into its collapsed
"Worked for ..." row, so a report written before the turn's last tool call is
hidden from the reader. The standing rule is: run every tool call first, write
the report last. This hook enforces it.

How it decides:
- It reads the session transcript back to the last message the person typed.
- If an assistant text block in this turn already looks like a report (it opens
  with a `## ` heading, or runs to REPORT_CHARS characters or more), the tool
  call is refused once, with the reason.
- A second attempt at a tool call after the same report passes, so a call that
  is really needed still runs. The model must then write the report again after
  it, because the first copy is now hidden.
- Short progress notes ("Searching the full mailbox next") never trip it.
- Subagent calls pass: their text never reaches the reader directly.

Exit 0 = allow. Exit 2 + stderr = refuse, and the message goes to the model.
"""

import hashlib
import json
import os
import sys

REPORT_CHARS = 700
STATE_DIR = os.path.join(os.path.expanduser("~"), ".claude", "state", "report-last-guard")


def is_typed_prompt(entry):
    """A message the person typed: a user entry with text and no tool result."""
    if entry.get("type") != "user" or entry.get("isMeta"):
        return False
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {b.get("type") for b in content if isinstance(b, dict)}
        return "text" in kinds and "tool_result" not in kinds
    return False


def turn_texts(lines):
    """Assistant text blocks written since the last typed prompt, oldest first."""
    texts = []
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if is_typed_prompt(entry):
            break
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list):
            for block in reversed(content):
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(block.get("text") or "")
    texts.reverse()
    return texts


def looks_like_report(text):
    t = text.strip()
    return t.startswith("## ") or len(t) >= REPORT_CHARS


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if payload.get("agent_id"):
        return 0
    path = payload.get("transcript_path")
    if not isinstance(path, str) or not os.path.isfile(path):
        return 0
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            lines = fh.readlines()[-400:]
    except OSError:
        return 0

    reports = [t for t in turn_texts(lines) if looks_like_report(t)]
    if not reports:
        return 0

    key = hashlib.sha256(reports[-1].encode("utf-8", "ignore")).hexdigest()[:24]
    session = str(payload.get("session_id") or "unknown").replace("/", "_")[:80]
    state = os.path.join(STATE_DIR, session)
    try:
        if open(state, encoding="utf-8").read().strip() == key:
            return 0  # already warned about this report: let the needed call run
    except OSError:
        pass
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(state, "w", encoding="utf-8") as fh:
            fh.write(key)
    except OSError:
        return 0

    print(
        "Tool call refused: this turn already holds the report. Orca folds text that a "
        "tool call follows into 'Worked for ...', so running this call would hide the "
        "report from the reader.\n\n"
        "- If the call can wait, end the turn now with no more text.\n"
        "- If the call is needed, run it again (the second attempt passes), then write "
        "the report again in full after it, as the last thing in the turn.\n"
        "- Next time: run every tool call first (Agent X asks and clean-up included), "
        "then write the report.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
