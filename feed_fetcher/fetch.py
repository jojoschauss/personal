#!/usr/bin/env python3
"""Feed Fetcher: download public JSON feeds into /media on a schedule.

Honest by design: it sends its own User-Agent (set in the options), never a browser's.
A download only replaces the file when the answer is HTTP 200 and valid JSON, so the
sensors reading the file keep the last good data through failures. When a site refuses
(401/403/429) it waits at least an hour before asking again.
"""
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

OPTIONS = os.environ.get("OPTIONS_FILE", "/data/options.json")
MEDIA = os.environ.get("MEDIA_DIR", "/media")
REFUSED_WAIT = 3600
stop = threading.Event()


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def target(path):
    """Full path under the media folder; refuses anything that climbs out of it."""
    full = os.path.realpath(os.path.join(MEDIA, path))
    root = os.path.realpath(MEDIA)
    if not full.startswith(root + os.sep):
        raise ValueError(f"path leaves the media folder: {path}")
    return full


def fetch(feed, user_agent):
    """One download. Returns (ok, seconds to wait before the next try)."""
    every = int(feed["every_minutes"]) * 60
    req = urllib.request.Request(feed["url"], headers={"User-Agent": user_agent, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read(20 * 1024 * 1024)
        json.loads(body)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 429):
            log(feed["name"], f"refused (HTTP {e.code}); keeping the last file, next try in",
                max(every, REFUSED_WAIT) // 60, "min")
            return False, max(every, REFUSED_WAIT)
        log(feed["name"], f"failed (HTTP {e.code}); keeping the last file")
        return False, every
    except ValueError:
        log(feed["name"], "answer was not valid JSON; keeping the last file")
        return False, every
    except Exception as e:  # noqa: BLE001  (network errors, timeouts)
        log(feed["name"], "failed:", e, "- keeping the last file")
        return False, every
    dest = target(feed["path"])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(body)
    os.replace(tmp, dest)
    return True, every


def run(feed, user_agent):
    was_ok = None
    while not stop.is_set():
        ok, wait = fetch(feed, user_agent)
        if ok and was_ok is not True:
            log(feed["name"], "downloaded OK; refreshing every", feed["every_minutes"], "min")
        was_ok = ok
        stop.wait(wait)


def main():
    with open(OPTIONS) as f:
        opts = json.load(f)
    for feed in opts.get("feeds", []):
        target(feed["path"])
    log("feeds:", ", ".join(f["name"] for f in opts.get("feeds", [])) or "none")
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    threads = [threading.Thread(target=run, args=(f, opts["user_agent"]), daemon=True) for f in opts.get("feeds", [])]
    for t in threads:
        t.start()
    while not stop.is_set():
        stop.wait(1)


if __name__ == "__main__":
    sys.exit(main())
