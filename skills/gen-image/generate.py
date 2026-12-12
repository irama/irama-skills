#!/usr/bin/env python3
"""Generate an image with GPT Image 2.5 (or another hosted model) and save it locally.

    python3 generate.py --prompt "a lone lighthouse in fog" --out ~/Desktop/lighthouse.png
    python3 generate.py --model seedream --size 1:1 --ref https://... --prompt "..." --out out.png

Submit → poll → download, against the same image API host a companion app uses. Key
resolution order: $EVOLINK_API_KEY, then the key in that app's gitignored .env.local
(never copied, only read).
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

API = "https://api.evolink.ai/v1"
UA = "nano-banana-skill/1.0"
# Optional fallback: a path to another app's env file holding an EVOLINK_API_KEY.
# Unset by default, because the path names somebody's private project and because
# billing your images to another app's production key should be opted into, not
# inherited. Set GEN_IMAGE_FALLBACK_ENV to use it.
FALLBACK_ENV = os.path.expanduser(os.environ.get("GEN_IMAGE_FALLBACK_ENV", ""))

# Internal name → host model string. Matches the companion app's generate route.
MODELS = {
    "gpt25": "gpt-image-2.5-flare",            # the default: GPT Image 2.5 Flare
    "gpt25max": "gpt-image-2.5-sunburst",      # slower, more precise 2.5 variant
    "gpt2": "gpt-image-2",                     # the previous default
    "nb2": "gemini-3.1-flash-image-preview",   # Nano Banana 2 — up to 14 refs, no seed
    "seedream": "doubao-seedream-5.0-lite",    # up to 14 refs, quality param
    "qwen": "qwen-image-edit-plus",            # up to 3 refs, seed + negative prompt
    "zimage": "z-image-turbo",                 # text-to-image only
    "mj": "mj-v7",                             # Midjourney syntax; refs go in the prompt
    "nb3": "gemini-nano-banana-3",             # Nano Banana 3 — quality 1K/2K/4K, transparent, mask
}

FILES_API = "https://files-api.evolink.ai/api/v1/files/upload/base64"
GPT25_QUALITY = ["low", "medium", "high", "xhigh", "max"]
NB3_QUALITY = ["1K", "2K", "4K"]


PLACEHOLDER = "PASTE_CLAUDE_SKILLS_EVOLINK_KEY_HERE"


def api_key() -> str:
    key = (os.environ.get("EVOLINK_API_KEY") or "").strip()
    if key and key != PLACEHOLDER:
        return key
    # Fallback: another app's PRODUCTION key. It works, but every image generated this
    # way bills to that app and lands on its spend tile. Attribution by API key cannot
    # tell these images from that app's users'. Loud, not silent.
    if not FALLBACK_ENV:
        sys.exit("No API key. Set EVOLINK_API_KEY in your shell profile.")
    try:
        with open(FALLBACK_ENV, encoding="utf-8") as fh:
            m = re.search(r"^EVOLINK_API_KEY=(.+)$", fh.read(), re.M)
        if m:
            print(
                "WARNING: no dedicated EVOLINK_API_KEY set — falling back to the "
                "companion app's production key, so this image bills to that app. Fix: create a "
                "'claude-skills' key at https://evolink.ai/dashboard/keys and paste it "
                "into the EVOLINK_API_KEY export in ~/.zshrc.",
                file=sys.stderr,
            )
            return m.group(1).strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    sys.exit("No API key. Set EVOLINK_API_KEY in your shell profile, or point "
             "GEN_IMAGE_FALLBACK_ENV at an env file that holds one.")


def call(path: str, key: str, body=None):
    req = urllib.request.Request(
        API + path,
        data=json.dumps(body).encode() if body is not None else None,
        # The host 403s the default urllib User-Agent, so send a real one.
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": UA},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        return json.loads(res.read())


def upload(path: str, key: str) -> str:
    """Upload a local file to the host's file service; returns a public URL (kept 72 h)."""
    import base64
    with open(path, "rb") as fh:
        data = base64.b64encode(fh.read()).decode()
    req = urllib.request.Request(
        FILES_API,
        data=json.dumps({"base64_data": data, "file_name": os.path.basename(path)}).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "User-Agent": UA},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            url = (json.loads(res.read()).get("data") or {}).get("file_url")
    except urllib.error.HTTPError as e:
        sys.exit("Upload of %s failed: %s %s" % (path, e.code, e.read()[:200].decode("utf-8", "replace")))
    except (urllib.error.URLError, ValueError) as e:
        sys.exit("Upload of %s failed: %s" % (path, str(e)[:200]))
    if not url:
        sys.exit("Upload of %s returned no file_url" % path)
    return url


def as_url(ref: str, up) -> str:
    """A URL passes through; a local path is uploaded with `up`."""
    if re.match(r"https?://", ref, re.I):
        return ref
    p = os.path.expanduser(ref)
    if not os.path.isfile(p):
        sys.exit("Not a URL and not a file: " + ref)
    return up(p)


def build_body(a, up) -> dict:
    """Validate the flags for the chosen model and build the request body. No network
    except through `up` (the uploader), so a test can pass a fake."""
    nb3 = a.model == "nb3"
    body = {"model": MODELS[a.model], "prompt": a.prompt, "size": a.size}
    if a.model.startswith("gpt25"):
        if a.quality and a.quality not in GPT25_QUALITY:
            sys.exit("--quality for gpt25 models is one of " + "|".join(GPT25_QUALITY))
        body["quality"] = a.quality or "high"
    elif nb3:
        if a.quality and a.quality not in NB3_QUALITY:
            sys.exit("--quality for nb3 is one of " + "|".join(NB3_QUALITY))
        body["quality"] = a.quality or "2K"
    elif a.quality:
        sys.exit("--quality is only supported by the gpt25 models and nb3")
    if not nb3 and (a.background or a.mask):
        sys.exit("--background and --mask are only supported by nb3")
    if a.background:
        body["background"] = a.background
    if a.mask and not a.ref:
        sys.exit("--mask needs a --ref: the image to edit goes first")
    # Slice before uploading: refs past the 14 cap would be uploaded and then dropped.
    refs = [as_url(r, up) for r in (a.ref if a.model == "mj" else a.ref[:14])]
    if a.mask:
        body["mask_url"] = as_url(a.mask, up)
    if refs:
        # mj takes references inline in the prompt; everything else takes image_urls.
        if a.model == "mj":
            body["prompt"] = " ".join(refs) + " " + a.prompt + f" --ar {a.size}"
        else:
            body["image_urls"] = refs[:14]
    return body


def log_line(path, **kw) -> None:
    if path:
        with open(os.path.expanduser(path), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(kw, time=time.strftime("%Y-%m-%dT%H:%M:%S%z"))) + "\n")


def billed(st):
    """Billed cost in US dollars as the host reports it (usage.cost.usd), or None."""
    c = ((st.get("usage") or {}).get("cost") or {}).get("usd")
    return c if isinstance(c, (int, float)) else None


def finish(a, key, task_id) -> None:
    """Poll the task, download the results, and always leave a `done` task-log line."""
    logged = False  # a `done` line is written once; a later download failure must not add a second
    try:
        deadline = time.time() + a.timeout
        while time.time() < deadline:
            time.sleep(3)
            st = call("/tasks/" + task_id, key)
            status = st.get("status")
            if status in ("pending", "processing"):
                continue
            if status == "failed":
                log_line(a.task_log, event="done", task_id=task_id, status=status,
                         results=0, cost=billed(st))
                sys.exit("Generation failed: " + json.dumps(st.get("error"))[:400])
            urls = st.get("results") or []
            log_line(a.task_log, event="done", task_id=task_id, status=status,
                     results=len(urls), cost=billed(st))
            logged = True
            if not urls:
                sys.exit("Completed with no results: " + json.dumps(st)[:400])
            out = os.path.expanduser(a.out)
            stem, ext = os.path.splitext(out)
            for k, u in enumerate(urls if a.all_results else urls[:1]):
                dest = "%s-%d%s" % (stem, k, ext) if a.all_results else out
                dl = urllib.request.Request(u, headers={"User-Agent": UA})
                with urllib.request.urlopen(dl, timeout=120) as res, open(dest, "wb") as fh:
                    fh.write(res.read())
                print(dest)
            # The result URL is public for a while: pass it back as --ref to hold a style.
            print("url:", urls[0], file=sys.stderr)
            for k in ("usage", "cost", "credits", "price"):
                if k in st:
                    print(k + ":", json.dumps(st[k]), file=sys.stderr)
            for extra in urls[1:]:
                print("url:" if a.all_results else "also:", extra, file=sys.stderr)
            return
        log_line(a.task_log, event="done", task_id=task_id, status="timeout", results=0,
                 cost=None)
        sys.exit("Timed out after %ds — task %s may still finish; poll %s/tasks/%s"
                 % (a.timeout, task_id, API, task_id))
    except SystemExit:
        raise
    except Exception as e:  # HTTPError/URLError/JSON/download failure after submit
        if not logged:
            log_line(a.task_log, event="done", task_id=task_id, status="error", results=0,
                     cost=None)
        sys.exit("Task %s failed after submit (%s: %s); it may still finish, poll %s/tasks/%s"
                 % (task_id, type(e).__name__, str(e)[:200], API, task_id))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", required=True)
    ap.add_argument("--out", required=True, help="where to write the image")
    ap.add_argument("--model", default="gpt25", choices=sorted(MODELS))
    ap.add_argument("--quality", default=None,
                    help="gpt25 models: low|medium|high|xhigh|max (default high); "
                         "nb3: 1K|2K|4K (default 2K)")
    ap.add_argument("--background", choices=["auto", "transparent", "opaque"],
                    help="nb3 only; transparent returns a PNG with alpha")
    ap.add_argument("--mask", help="nb3 only: edit mask (URL or local path); white = edit")
    ap.add_argument("--all-results", action="store_true",
                    help="save every returned image as <stem>-<k>.png, in returned order")
    ap.add_argument("--task-log", help="append a JSON line at submit and one at completion")
    ap.add_argument("--size", default="16:9", help="aspect ratio, e.g. 16:9, 1:1, 4:5")
    ap.add_argument("--ref", action="append", default=[], help="reference image URL or local path (repeatable)")
    ap.add_argument("--timeout", type=int, default=600, help="seconds to wait before giving up")
    a = ap.parse_args()

    if a.task_log:
        # Check the log is writable before a paid submit: a failed write after it would
        # abandon a task that still bills.
        try:
            open(os.path.expanduser(a.task_log), "a", encoding="utf-8").close()
        except OSError as e:
            sys.exit("Cannot write --task-log %s: %s. Nothing was submitted." % (a.task_log, e))
    key = api_key()
    body = build_body(a, lambda p: upload(p, key))

    task = call("/images/generations", key, body)
    task_id = task.get("id")
    if not task_id:
        sys.exit("No task id in submit response: " + json.dumps(task)[:400])
    print("task", task_id, "submitted", file=sys.stderr)
    log_line(a.task_log, event="submit", task_id=task_id, model=a.model,
             quality=body.get("quality"))

    finish(a, key, task_id)


if __name__ == "__main__":
    main()
