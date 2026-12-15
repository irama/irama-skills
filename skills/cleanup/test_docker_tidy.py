#!/usr/bin/env python3
"""Hermetic self-check for docker_tidy.py and the volume rows. Run: python3 skills/cleanup/test_docker_tidy.py

A fake `docker` and `supabase` sit first on PATH in a temp folder and log every call. Nothing real is touched.
"""
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import apply as A  # noqa: E402
import docker_tidy as DT  # noqa: E402
import make_brief as MB  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  [{detail}]"))
    if not cond:
        FAILS.append(name)


FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE_DIR"]
a = sys.argv[1:]
open(d + "/calls.log", "a").write(json.dumps(["docker"] + a) + "\n")
st = json.load(open(d + "/state.json"))
if a[0] == "info":
    sys.exit(0 if st["up"] else 1)
if a[:2] == ["ps", "-a"]:
    print("\n".join("\t".join(c) for c in st["containers"]))
elif a[0] == "ps":
    print("\n".join(st["running_names"]))
elif a[0] == "rm":
    st["containers"] = [c for c in st["containers"] if c[0] != a[-1]]
elif a[:2] == ["image", "ls"]:
    print("\n".join("\t".join(i) for i in st["images"]))
elif a[:2] == ["system", "df"]:
    print(json.dumps(st["volumes"]))
elif a[0] == "rmi":
    pass
elif a[:2] == ["volume", "inspect"]:
    print(json.dumps([st.get("inspect", {}).get(a[2], {})]))
elif a[0] == "run":
    name = a[a.index("-v") + 1].split(":")[0]
    if name in st.get("unreadable", []):
        sys.exit(1)
    if name in st.get("ls_failed", []):  # the container started but ls failed: no end marker
        print("__LS__")
        sys.exit(0)
    print("latest: Pulling from library/alpine", file=sys.stderr)
    print("\n".join(["__LS__"] + st.get("contents", {}).get(name, []) + ["__END__"]))
elif a[:2] == ["volume", "rm"]:
    st["volumes"] = [v for v in st["volumes"] if v["Name"] != a[2]]
json.dump(st, open(d + "/state.json", "w"))
'''
FAKE_SUPA = '#!/bin/sh\necho "supabase $@" >> "$FAKE_DIR/calls.log"\n'


def calls(fake):
    p = Path(fake, "calls.log")
    return [json.loads(x) if x.startswith("[") else x.split() for x in p.read_text().splitlines()] if p.exists() else []


def main():
    tmp = Path(os.path.realpath(tempfile.mkdtemp()))
    bindir, fake = tmp / "bin", tmp / "fake"
    bindir.mkdir()
    fake.mkdir()
    for n, body in (("docker", FAKE_DOCKER), ("supabase", FAKE_SUPA)):
        (bindir / n).write_text(body)
        (bindir / n).chmod(0o755)
    os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
    os.environ["FAKE_DIR"] = str(fake)
    home = tmp / "home"
    repo = tmp / "app"
    (repo / "supabase").mkdir(parents=True)
    (repo / "supabase" / "config.toml").write_text('project_id = "appdb"\n')
    os.system(f"git -C {repo} init -q && GIT_COMMITTER_DATE=2020-01-01T00:00:00 git -C {repo} -c user.name=t -c user.email=t@e.invalid commit -q --allow-empty -m x --date='2020-01-01T00:00:00'")
    state = {"up": True,
             "containers": [["c1", "web", "exited"], ["c2", "api-test-999999", "running"], ["c3", "db", "running"]],
             "running_names": ["supabase_db_appdb", "db"],
             "images": [["i1", "node"], ["i2", "supabase/postgres"], ["i3", "public.ecr.aws/supabase/studio"]],
             "volumes": [{"Name": "old_data", "Size": "1.2GB", "Links": 0}, {"Name": "live_data", "Size": "5MB", "Links": 1},
                         {"Name": "supabase_db_appdb", "Size": "9GB", "Links": 0, "Labels": "com.supabase.cli.project=appdb"}]}
    (fake / "state.json").write_text(json.dumps(state))
    tools = DT.real_tools(home)
    tools["pid_alive"] = lambda pid: False  # pid 999999 is gone
    d = {"repos": [{"path": str(repo)}]}
    out = DT.tidy(d, tools, now=time.time())
    log = calls(fake)
    left = [c[0] for c in json.loads((fake / "state.json").read_text())["containers"]]
    check("a seeded stopped container is removed", "c1" not in left, left)
    check("a running test-named container is never removed", "c2" in left and not any(c[1] == "rm" and "-f" in c for c in log), (left, log))
    check("a live container stays", "c3" in left, left)
    check("old images are removed one by one, Supabase images kept", [c[2] for c in log if c[1] == "rmi"] == ["i1"] and not any(c[1:3] == ["image", "prune"] for c in log), log)
    check("a Supabase-labelled volume is not listed as unused", [v["name"] for v in out["volumes"]] == ["old_data"], out["volumes"])
    stop = [c for c in log if c[0] == "supabase"]
    check("an idle Supabase stack is stopped, data kept", stop and stop[0][1:] == ["stop", "--project-id", "appdb"], stop)
    check("no call carries --volumes, --no-backup, volume prune or rm -v",
          not any("--volumes" in c or "--no-backup" in c or c[1:3] == ["volume", "prune"] or (c[1] == "rm" and "-v" in c) for c in log), log)
    check("no volume was removed by the tidy", not any(c[1:3] == ["volume", "rm"] for c in log if c[0] == "docker"), log)
    check("only the unused volume is listed", [v["name"] for v in out["volumes"]] == ["old_data"], out["volumes"])
    check("an unlabelled named volume: Keep, with its contents and why", out["volumes"][0]["recommendation"] == "keep"
          and out["volumes"][0]["holds"] == "nothing (it is empty)" and "cannot tell what owns it" in out["volumes"][0]["why"], out["volumes"])
    check("the peek mounts the volume read-only with no network",
          ["docker", "run", "--rm", "-q", "--network", "none", "-v", "old_data:/v:ro", DT.PEEK_IMAGE, "sh", "-c", "echo __LS__ && ls -A /v && echo __END__"] in log,
          [c for c in log if c[1] == "run"])

    # inspection: an anonymous volume, a live repo's database, a stack whose repo is gone
    anon = "ab" * 32
    st2 = dict(state, volumes=[{"Name": anon, "Size": "40MB", "Links": 0},
                               {"Name": "app-local_db-data", "Size": "5GB", "Links": 0},
                               {"Name": "gone-stack_cache", "Size": "1MB", "Links": 0},
                               {"Name": "app-local_cache", "Size": "2GB", "Links": 0},
                               {"Name": "blind", "Size": "1MB", "Links": 0},
                               {"Name": "app-local_redis", "Size": "1MB", "Links": 0},
                               {"Name": "app-local_tmp", "Size": "1MB", "Links": 0},
                               {"Name": "app-local_empty", "Size": "0B", "Links": 0},
                               {"Name": "half", "Size": "1MB", "Links": 0},
                               {"Name": "app-local_db-empty", "Size": "0B", "Links": 0}],
               unreadable=["blind"], ls_failed=["half"],
               inspect={"app-local_db-data": {"CreatedAt": "2026-10-01T00:00:00Z", "Labels": {"com.docker.compose.project": "app-local", "com.docker.compose.volume": "db-data"}},
                        "gone-stack_cache": {"Labels": {"com.docker.compose.project": "gone-stack"}},
                        "app-local_empty": {"Labels": {"com.docker.compose.project": "app-local"}},
                        "app-local_db-empty": {"Labels": {"com.docker.compose.project": "app-local"}},
                        "app-local_cache": {"Labels": {"com.docker.compose.project": "app-local", "com.docker.compose.volume": "cache"}}},
               contents={"app-local_db-data": ["PG_VERSION", "base", "global"], anon: ["a", "b", "c", "d", "e", "f", "g"],
                         "app-local_cache": ["PG_VERSION", "base"], "app-local_redis": ["appendonlydir"], "app-local_tmp": ["x.bin"]})
    (fake / "state.json").write_text(json.dumps(st2))
    got = {v["name"]: v for v in DT.tidy(d, tools)["volumes"]}
    check("an anonymous volume: Remove, with its files listed", got[anon]["recommendation"] == "remove"
          and got[anon]["holds"] == "files a, b, c, d, e, f and 1 more" and "anonymous" in got[anon]["why"], got[anon])
    check("a live repo's Postgres volume: Keep, naming the repo and the date", got["app-local_db-data"]["recommendation"] == "keep"
          and got["app-local_db-data"]["holds"] == "a Postgres database folder" and "app" in got["app-local_db-data"]["why"]
          and "2026-10-01" in got["app-local_db-data"]["why"], got["app-local_db-data"])
    check("a stack with no repo left: Remove", got["gone-stack_cache"]["recommendation"] == "remove"
          and "no repo on this machine" in got["gone-stack_cache"]["why"], got["gone-stack_cache"])
    check("a database found by the peek is kept whatever its name", got["app-local_cache"]["recommendation"] == "keep"
          and "holds a database" in got["app-local_cache"]["why"], got["app-local_cache"])
    check("a volume the peek could not read is kept", got["blind"]["recommendation"] == "keep"
          and got["blind"]["holds"] == "contents not read", got["blind"])
    check("pull messages on stderr never read as files", "Pulling" not in json.dumps(got))
    check("a Redis 7 append-only folder reads as a database", "holds a database" in got["app-local_redis"]["why"], got["app-local_redis"])
    check("a live repo's non-empty volume with no known marker is kept", got["app-local_tmp"]["recommendation"] == "keep", got["app-local_tmp"])
    check("a listing with no end marker counts as unread, so it is kept", got["half"]["recommendation"] == "keep"
          and got["half"]["holds"] == "contents not read", got["half"])
    check("an empty data-named volume may go too", got["app-local_db-empty"]["recommendation"] == "remove", got["app-local_db-empty"])
    check("a live repo's empty volume may go", got["app-local_empty"]["recommendation"] == "remove", got["app-local_empty"])
    (fake / "state.json").write_text(json.dumps(state))

    # an active repo keeps its Supabase stack
    (fake / "calls.log").unlink()
    tools["idle_days"] = lambda r, n: 0.5
    DT.tidy(d, tools)
    check("a recently active repo's stack is left running", not [c for c in calls(fake) if c[0] == "supabase"])

    # daemon down: one skip line, no other call, exit 0
    (fake / "calls.log").unlink()
    (fake / "state.json").write_text(json.dumps(dict(state, up=False)))
    down = DT.tidy(d, tools)
    check("daemon down gives one skip line", down["skipped"] and down["lines"] == [DT.SKIP_LINE] and down["volumes"] == [], down)
    check("daemon down makes no call but info", [c[1] for c in calls(fake)] == ["info"], calls(fake))
    run = tmp / "run"
    os.environ["HOME"] = str(home)
    check("main exits 0 with the daemon down", DT.main([str(run)]) == 0 and json.loads((run / "docker.json").read_text())["skipped"])

    # brief row and apply
    (fake / "state.json").write_text(json.dumps(state))
    rows = {"push": [], "abandoned": [], "volumes": [{"key": "vol-old_data", "name": "old_data", "size": "1.2GB", "options": [MB.REMOVE_VOL, MB.KEEP_VOL], "recommendation": MB.KEEP_VOL},
                                                       {"key": "vol-live_data", "name": "live_data", "size": "5MB", "options": [MB.REMOVE_VOL, MB.KEEP_VOL], "recommendation": MB.KEEP_VOL}]}
    (run / "docker.json").write_text(json.dumps(out))
    built = MB.build_rows({"repos": [], "groups": {}, "counts": {"repos": 0, "worktrees": 0, "fetch_failures": 0}}, run, "r", "/nonexistent", home=home)
    check("an unused volume becomes a Keep-recommended brief row", [v["name"] for v in built["volumes"]] == ["old_data"] and built["volumes"][0]["recommendation"] == MB.KEEP_VOL, built["volumes"])
    md = MB.render(built)
    check("the brief shows the volume with its size", "old_data" in md and "1.2GB" in md and 'data-note="vol-old_data"' in md)
    check("a Keep row says what it holds and why", "**What it holds:** nothing (it is empty)." in md and "**Why keep it:**" in md)
    anon = "cd" * 32
    (run / "docker.json").write_text(json.dumps(dict(out, volumes=out["volumes"] + [
        {"name": anon, "size": "40MB", "holds": "files a", "recommendation": "remove", "why": "It is an anonymous volume."}])))
    built = MB.build_rows({"repos": [], "groups": {}, "counts": {"repos": 0, "worktrees": 0, "fetch_failures": 0}}, run, "r", "/nonexistent", home=home)
    md = MB.render(built)
    check("a clear removal joins the volume bulk question, under a short name", "Remove these unused Docker volumes?" in md
          and f'data-note="{MB.VOL_BULK_KEY}"' in md and f"anonymous volume {anon[:12]} (40MB): holds files a. It is an anonymous volume." in md
          and f'data-note="vol-{anon}"' not in md)
    check("the verdict says untouched removes the bulk volumes", "remove 1 unused Docker volume for good" in md)
    (fake / "calls.log").unlink()
    run2 = tmp / "run2"
    run2.mkdir()
    apply = lambda notes: A.apply_all(rows, {"repos": []}, {"notes": notes}, run2, home, lambda ok: {}, lambda: ({}, True), lambda *a: [],
                                      {"docker": DT.docker}, lambda **k: None)
    res = apply({"vol-old_data": MB.REMOVE_VOL})
    vols = [v["Name"] for v in json.loads((fake / "state.json").read_text())["volumes"]]
    check("a ticked volume row is removed", res["vol-old_data"]["status"] == "volume removed" and "old_data" not in vols, res["vol-old_data"])
    check("an unticked volume row stays", res["vol-live_data"]["status"] == "kept" and "live_data" in vols, res["vol-live_data"])
    check("apply's only removal call is a plain volume rm", [c for c in calls(fake) if c[1] == "volume"] == [["docker", "volume", "rm", "old_data"]], calls(fake))
    res2 = A.apply_all(rows, {"repos": []}, {"notes": {"vol-live_data": "none"}}, tmp / "run3", home, lambda ok: {}, lambda: ({}, True), lambda *a: [],
                       {"docker": DT.docker}, lambda **k: None)
    both = A.apply_all(rows, {"repos": []}, {"notes": {"vol-live_data": f"{MB.REMOVE_VOL}, {MB.KEEP_VOL}"}}, tmp / "run4", home, lambda ok: {}, lambda: ({}, True), lambda *a: [],
                       {"docker": DT.docker}, lambda **k: None)
    check("both boxes ticked on a volume row asks, without a crash", both["vol-live_data"]["status"] == "asked" and "Docker/" in both["vol-live_data"]["text"], both["vol-live_data"])
    check("an emptied group removes nothing", res2["vol-live_data"]["status"] == "none", res2["vol-live_data"])
    try:
        DT.docker("system", "prune", "--volumes")
        check("the docker wrapper refuses --volumes", False)
    except AssertionError:
        check("the docker wrapper refuses --volumes", True)
    if FAILS:
        print(f"\n{len(FAILS)} failed")
        return 1
    print("\nall passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
