"""`python -m jobhunter --workspace WS apply-queue [--status tailored] [--limit N] [--no-submit]`

Runs the token-free `apply` for every job with the given tracker status, one after another, and prints ONE JSON summary:
  {"applied": [...], "ready": [...], "needs_answers": [{"job_id", "questions"}], "blocked": [...],
   "needs_claude": [...], "failed": [...], "skipped": [...], "skipped_no_runner": [{"job_id", "ats", "reason"}]}

- Greenhouse / Ashby jobs first, Workday jobs last (each Workday job waits its turn: throttle.wait_turn, >= 60 s apart).
- Max N applications per company per day (config/search.json max_per_company_per_day, default 2), counted live.
- Never re-applies: jobs already applied (status or date_applied) are skipped, and apply() refuses them too.
- The site is resolved first (apply_url, url, job_id): Workday / Greenhouse / Ashby run; amazon.jobs goes to needs_claude;
  LinkedIn / Lever / Workable / other sites are listed under skipped_no_runner with the reason (no browser opened).
- A Workday 429 (status rate_limited) stops the remaining Workday jobs for this run; the others continue.
"""
import time

from . import autoapply
from .workspace import Workspace, today

DONE = ("applied", "rejected", "interview", "offer", "closed")


def _order(rows):
    """Non-Workday first, Workday last; inside each group the tracker's score, best first."""
    def key(r):
        try:
            score = -float(r.get("score") or 0)
        except ValueError:
            score = 0
        return (autoapply.resolve_ats(r)[0] == "workday", score)
    return sorted(rows, key=key)


def run(ws, status="tailored", limit=None, submit=None, log=print, apply_fn=None):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    apply_fn = apply_fn or autoapply.apply
    cap = int((ws.cfg("search", {}) or {}).get("max_per_company_per_day") or 2)
    out = {"date": today(), "status": status, "applied": [], "ready": [], "needs_answers": [], "blocked": [], "needs_claude": [], "failed": [], "skipped": [], "skipped_no_runner": []}
    t0, done, wd_stopped = time.time(), 0, False
    for r in _order([r for r in ws.load_tracker() if r.get("status") == status]):
        if limit and done >= limit:
            break
        jid = r["job_id"]
        cur = next((x for x in ws.load_tracker() if x["job_id"] == jid), r)  # the tracker may have changed meanwhile
        item = {"job_id": jid, "company": cur["company"][:40], "title": cur["title"][:60]}
        if cur.get("status") != status:
            out["skipped"].append({**item, "reason": f"status is now {cur.get('status')}"})
            continue
        if cur.get("status") in DONE or cur.get("date_applied") or cur.get("submitted_by"):
            out["skipped"].append({**item, "reason": "already applied - never apply twice"})
            continue
        rows = ws.load_tracker()
        same = sum(1 for x in rows if x["company"] == cur["company"] and x["status"] == "applied" and x.get("date_applied") == today())
        if same >= cap:
            out["skipped"].append({**item, "reason": f"already {same} applications to this company today (max {cap})"})
            continue
        ats, _, why = autoapply.resolve_ats(cur)
        if ats not in autoapply.RUNNERS:  # decided before opening a browser; does not count against --limit
            (out["needs_claude"] if ats == "amazon" else out["skipped_no_runner"]).append({**item, "ats": ats, "reason": why})
            continue
        is_wd = ats == "workday"
        if is_wd and wd_stopped:
            out["skipped"].append({**item, "reason": "Workday rate limit (429) earlier in this run - try later"})
            continue
        log(f"[{done + 1}] {item['company']} - {item['title']}")
        try:
            res = apply_fn(ws, jid, submit=submit) or {}
        except Exception as e:  # one broken job never stops the queue
            res = {"status": "error", "detail": f"{type(e).__name__}: {str(e)[:300]}"}
        done += 1
        st = res.get("status")
        log(f"    {st} {str(res.get('detail') or '')[:120]}")
        if st == "applied":
            out["applied"].append(item)
        elif st == "ready":
            out["ready"].append(item)
        elif st == "needs_answers":
            out["needs_answers"].append({**item, "questions": res.get("questions") or [], "errors": res.get("errors") or [],
                                         **({"essays": res["essays"]} if res.get("essays") else {})})
        elif st == "blocked":
            out["blocked"].append({**item, "detail": str(res.get("detail") or "")[:300]})
        elif st == "needs_claude":
            out["needs_claude"].append({**item, "detail": str(res.get("detail") or "")[:300], **({"essays": res["essays"]} if res.get("essays") else {})})
        elif st == "closed":
            out["skipped"].append({**item, "reason": "posting closed"})
        elif st == "not_eligible":
            out["skipped"].append({**item, "reason": str(res.get("detail") or "posting rules out sponsorship")[:200]})
        else:
            if st == "rate_limited":
                wd_stopped = True
            out["failed"].append({**item, "status": st, "detail": str(res.get("detail") or "; ".join(res.get("problems") or []))[:400],
                                  **({"problems": res["problems"][:12]} if res.get("problems") else {})})
    out["counts"] = {k: len(out[k]) for k in ("applied", "ready", "needs_answers", "blocked", "needs_claude", "failed", "skipped", "skipped_no_runner")}
    out["minutes"] = round((time.time() - t0) / 60, 1)
    return out
