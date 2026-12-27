"""Rate limiting for Workday (HTTP 429 "Too Many Requests", Dec 2026).

Two tools:
  wait_turn(ws, key, gap, job)  - cross-process spacing: at least `gap` seconds between the starts of two different
                                  jobs on Workday (the runner's apply + precheck). State: data/throttle.json.
  Backoff                       - in-process retry policy for HTTP calls (job search): exponential backoff on 429
                                  (Retry-After honoured), per-host spacing, and a global stop after N 429s.
"""
import json
import random
import threading
import time
from urllib.parse import urlparse

DEFAULT_GAP = 60          # seconds between two Workday applications (any tenant)
BACKOFF_BASE = 15         # first wait after a 429, doubled each time
BACKOFF_MAX = 240
MAX_RETRIES = 3           # per request
GLOBAL_STOP = 6           # 429s in one process before every further Workday call is refused


class RateLimited(Exception):
    """Workday keeps answering 429: stop calling it for now."""


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def wait_turn(ws, key="workday", gap=DEFAULT_GAP, job="", sleep=time.sleep, now=time.time):
    """Block until `gap` seconds have passed since the last Workday job started (any process), then record this one.
    The same job asking again (precheck, then apply) does not wait. Returns the seconds waited."""
    path = ws.data / "throttle.json"
    ws.data.mkdir(parents=True, exist_ok=True)
    waited = 0.0
    lock = getattr(ws, "tracker_lock", None)
    for _ in range(2):
        d = _load(path)
        last = d.get(key) or {}
        if job and last.get("job") == job:
            break
        left = float(last.get("t") or 0) + gap - now()
        if left <= 0:
            break
        sleep(left)
        waited += left
    d = _load(path)
    d[key] = {"t": now(), "job": job}
    if callable(lock):
        try:
            with lock():
                path.write_text(json.dumps(d, indent=1), encoding="utf-8")
            return round(waited, 1)
        except Exception:
            pass
    path.write_text(json.dumps(d, indent=1), encoding="utf-8")
    return round(waited, 1)


def backoff_seconds(attempt, retry_after=None):
    """attempt 0,1,2 -> 15, 30, 60 s (+ jitter), capped; a numeric Retry-After header wins when larger."""
    s = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** attempt)) + random.uniform(0, 3)
    try:
        if retry_after is not None:
            s = max(s, min(BACKOFF_MAX, float(retry_after)))
    except (TypeError, ValueError):
        pass
    return s


class Backoff:
    """Thread-safe request policy for one search run: per-host spacing + 429 backoff + global stop."""

    def __init__(self, min_gap=2.0, max_retries=MAX_RETRIES, global_stop=GLOBAL_STOP, sleep=time.sleep, now=time.monotonic,
                 jitter=0.0, shared=False):
        """shared=True: one spacing for ALL hosts (overnight Workday search: >= min_gap..min_gap+jitter between any two calls)."""
        self.min_gap, self.max_retries, self.global_stop = min_gap, max_retries, global_stop
        self.jitter, self.shared = jitter, shared
        self.sleep, self.now = sleep, now
        self.lock = threading.Lock()
        self.last = {}
        self.hits = 0
        self.stopped = False

    def _space(self, host):
        with self.lock:
            t = self.now()
            host = "*" if self.shared else host
            gap = self.min_gap + (random.uniform(0, self.jitter) if self.jitter else 0)
            nxt = max(t, self.last.get(host, -1e9) + gap)
            self.last[host] = nxt
        if nxt > t:
            self.sleep(nxt - t)

    def call(self, fn, url):
        """fn() -> response with .status_code / .headers. Retries 429 with backoff; raises RateLimited when exhausted."""
        host = urlparse(url).netloc.lower()
        for attempt in range(self.max_retries + 1):
            if self.stopped:
                raise RateLimited(f"Workday rate limit: stopped after {self.hits} 429 responses")
            self._space(host)
            r = fn()
            if getattr(r, "status_code", 200) != 429:
                return r
            with self.lock:
                self.hits += 1
                if self.hits >= self.global_stop:
                    self.stopped = True
            if attempt < self.max_retries and not self.stopped:
                self.sleep(backoff_seconds(attempt, (getattr(r, "headers", {}) or {}).get("Retry-After")))
        raise RateLimited(f"{host}: still 429 after {self.max_retries} retries")
