import json
import os
import subprocess
import sys
import tempfile

HOOK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "report-last-guard.py")


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def tool_result():
    return {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def say(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def call():
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}}


def run(entries, home, payload_extra=None):
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
        fh.write("\n".join(json.dumps(e) for e in entries) + "\n")
    payload = {"transcript_path": fh.name, "session_id": "s1", "tool_name": "Bash"}
    payload.update(payload_extra or {})
    env = dict(os.environ, HOME=home)
    return subprocess.run([sys.executable, HOOK], input=json.dumps(payload), text=True,
                          capture_output=True, env=env).returncode


def test_all():
    home = tempfile.mkdtemp()
    # i) progress note before a tool call passes
    assert run([user("go"), say("Searching the mailbox next."), call()], home) == 0
    # ii) a report followed by a tool call is refused once, then allowed
    rep = [user("go"), call(), tool_result(), say("## App > Thing\n\n### Task\n\nDone."), call()]
    assert run(rep, home) == 2
    assert run(rep, home) == 0
    # iii) a report from an earlier turn does not block this turn
    assert run([user("a"), say("## Old report"), user("b"), call()], tempfile.mkdtemp()) == 0
    # iv) a long text without a heading counts as a report
    assert run([user("go"), say("x" * 800), call()], tempfile.mkdtemp()) == 2
    # v) subagent calls pass
    assert run(rep, tempfile.mkdtemp(), {"agent_id": "a1"}) == 0


if __name__ == "__main__":
    test_all()
    print("ok")
