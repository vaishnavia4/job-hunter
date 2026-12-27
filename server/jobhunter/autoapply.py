"""Token-free application runner: `python -m jobhunter --workspace WS apply <job_id|folder> [--no-submit]`.

Drives one whole application with the proven page scripts (workspace `.playwright-mcp/*.js`) through a small Node
shim (runner/run.mjs) attached to a dedicated Chrome over CDP: sign in -> fill -> read back -> final-check -> submit ->
screenshot -> tracker. No model is involved; the command prints ONE compact JSON result. A model (or the user) is only
needed when the result is not `applied`/`ready`:

  needs_answers       questions the answer bank cannot answer -> record the answers, run `apply` again (it resumes)
  final_check_failed  final-check problems (includes AI-agent disclosure STOP) -> fix / hand to the user
  blocked             captcha or a box only the user may tick -> BLOCKERS.md
  needs_claude        a path this runner does not automate yet (password reset, unsupported ATS, unclear page)
  error               something broke; see `detail` and the log file

The browser window stays open between runs, so a re-run continues from the step the form is on.
"""
import json
from datetime import datetime
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import answers, throttle
from .workspace import Workspace, load_json, today

# A second batch can run beside the first: JH_SLOT=2 gets its own Chrome (profile + debugging port) and its own
# helper ports, so the two never share a login server or a browser tab.
SLOT = max(1, int(os.environ.get("JH_SLOT") or 1))
CDP_PORT = 9377 + (SLOT - 1)
BASE_PORTS = {"answer": 47615, "cred": 47613, "url": 47614}
ANSWER_PORT, CRED_PORT, URL_PORT = (BASE_PORTS[k] + 10 * (SLOT - 1) for k in ("answer", "cred", "url"))


def _slot_ports(text):
    """Page scripts name the helper ports literally; point them at this slot's servers."""
    if SLOT == 1:
        return text
    for k, port in (("answer", ANSWER_PORT), ("cred", CRED_PORT), ("url", URL_PORT)):
        text = text.replace(str(BASE_PORTS[k]), str(port))
    return text
RUNNER = Path(__file__).resolve().parent / "runner"


RUNNERS = ("workday", "greenhouse", "ashby")  # sites with a token-free runner
ATS_HOSTS = (  # (url pattern, ats) - first match wins
    (r"myworkdayjobs[.]com|myworkdaysite[.]com", "workday"),
    (r"greenhouse[.]io|[?&]gh_jid=", "greenhouse"),
    (r"ashbyhq[.]com|[?&]ashby_jid=", "ashby"),
    (r"lever[.]co\b|[?&]lever-(source|origin)=", "lever"),
    (r"amazon[.]jobs\b", "amazon"),
    (r"linkedin[.]com", "linkedin"),
    (r"workable[.]com", "workable"),
    (r"smartrecruiters[.]com", "smartrecruiters"),
    (r"icims[.]com", "icims"),
    (r"rippling[.]com", "rippling"),
    (r"successfactors|jobs[.]sap[.]com", "successfactors"),
    (r"taleo[.]net", "taleo"),
)


def detect_ats(url):
    u = (url or "").lower()
    for rx, ats in ATS_HOSTS:
        if re.search(rx, u):
            return ats
    return "other"


def resolve_ats(row):
    """-> (ats, url, reason). Looks at apply_url, url and the job_id ('gh:<board>:<id>', 'ab:<org>:<uuid>') so jobs
    tracked as ats=other / linkedin still go to a runner when the posting is really Greenhouse / Ashby / Workday.
    reason explains why a job has no runner (ats not in RUNNERS)."""
    urls = [u for u in (row.get("apply_url"), row.get("url")) if u]
    found = [(detect_ats(u), u) for u in urls]
    for ats, u in found:
        if ats in RUNNERS:
            if ats == "ashby" and "ashbyhq.com" not in u.lower():  # Ashby embedded on a company site (?ashby_jid=)
                m = re.match(r"ab:([^:]+):([0-9a-f-]{20,})$", row.get("job_id") or "", re.I)
                if not m:
                    continue
                u = f"https://jobs.ashbyhq.com/{m.group(1)}/{m.group(2)}"
            return ats, u, ""
    jid = row.get("job_id") or ""
    m = re.match(r"gh:([^:]+):([0-9]+)$", jid)
    if m:
        return "greenhouse", f"https://job-boards.greenhouse.io/{m.group(1)}/jobs/{m.group(2)}", ""
    m = re.match(r"ab:([^:]+):([0-9a-f-]{20,})$", jid, re.I)
    if m:
        return "ashby", f"https://jobs.ashbyhq.com/{m.group(1)}/{m.group(2)}", ""
    ats = next((a for a, _ in found if a != "other"), None) or (row.get("ats") or "other").lower()
    ats = "linkedin" if ats.startswith("linkedin") else ats
    url = urls[0] if urls else ""
    if ats == "ashby":
        reason = "Ashby form embedded on the company site and the Ashby board name is unknown"
    elif ats == "linkedin":
        reason = "LinkedIn link only (discovery only, no company ATS link found)"
    elif ats == "amazon":
        reason = "amazon.jobs has its own account flow - browser tools"
    else:
        reason = f"no token-free runner for {ats if ats != 'other' else (url.split('/')[2] if url.count('/') >= 2 else 'this site')}"
    return ats, url, reason


# ---------------------------------------------------------------- local helper servers (127.0.0.1 only)
def _serve(port, handler):
    try:
        s = ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        return None  # already running (e.g. scripts/answer_server.py) - reuse it
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def _json_handler(get=None, post=None):
    class H(BaseHTTPRequestHandler):
        def _send(self, obj, code=200):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                self._send(get(self.path) if get else {})
            except Exception as e:
                self._send({"status": "ERROR", "error": str(e)[:200]}, 500)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", 0))
                self._send(post(self.path, json.loads(self.rfile.read(n) or b"{}")) if post else {})
            except Exception as e:
                self._send({"status": "ERROR", "error": str(e)[:200]}, 500)

        def log_message(self, *a):
            pass
    return H


_CTX = {}
PRIOR_APP_RX = re.compile(r"have you (ever |previously |already |recently )?(applied|submitted an application|interviewed)"
                          r"|(previously|ever|already|recently) applied|applied (to|for|with) (us|[a-z0-9&.' -]{2,40}) (before|previously|in the past)"
                          r"|prior application|previous(ly)? (submitted )?application|past application", re.I)
# "Have you ever worked for or applied to X?" also asks about employment: not a tracker fact
PRIOR_APP_EXCLUDE = re.compile(r"\b(worked|employed|employee|contractor|intern(ed)?|referred)\b", re.I)


def _co_key(s):
    return re.sub(r"\b(inc|llc|corp|corporation|co|company|ltd|plc|group|holdings|the|usa|us)\b|[^a-z0-9]", "", str(s or "").lower())


def _wd_tenant(url):
    m = re.search(r"//([a-z0-9-]+)\.wd\d+\.myworkday(jobs|site)\.com", str(url or "").lower())
    return m.group(1) if m else ""


def _earlier_rows(ws):
    """Other tracker rows for the employer being applied to: same company name ('Comcast' = 'Comcast (CC) of Willow
    Grove', answers.same_company) or the same Workday tenant (comcast.wd5)."""
    me, jid = _CTX.get("company"), _CTX.get("job_id")
    rows = ws.load_tracker()
    cur = next((r for r in rows if r["job_id"] == jid), {})
    tenant = _wd_tenant(cur.get("apply_url") or cur.get("url"))
    return [r for r in rows if r["job_id"] != jid and (answers.same_company(r.get("company"), me)
            or (tenant and _wd_tenant(r.get("apply_url") or r.get("url")) == tenant))]


def _prior_application(ws, label):
    """'Have you ever applied to this company?' is a fact the tracker knows (data/tracker.csv): Yes when an earlier
    row for the same company (normalized name) was applied, else No. -> (yes: bool, count) or None."""
    if not PRIOR_APP_RX.search(label or "") or PRIOR_APP_EXCLUDE.search(label or "") or not _CTX.get("company"):
        return None
    n = sum(1 for r in _earlier_rows(ws)
            if r.get("status") in ("applied", "rejected", "assessment", "interview", "offer") or r.get("date_applied"))
    return n > 0, n


WHEN_WHERE_RX = re.compile(r"(if (yes|so),? )?(please )?(tell us |specify |indicate |provide |list |share )?(the )?"
                           r"(when and where|when and for which (role|position|job)|(date|when).{0,30}(position|role|job title)s?\b.{0,20}applied)", re.I)


def _prior_detail(ws, label):
    """Follow-up to the prior-application question ("When and where?"): month, year and role of the last one."""
    if not WHEN_WHERE_RX.match((label or "").strip()) or not _CTX.get("company"):
        return None
    prev = sorted((r for r in _earlier_rows(ws) if r.get("date_applied")), key=lambda r: r["date_applied"], reverse=True)
    if not prev:
        return None
    parts = []
    for r in prev[:3]:  # newest first, at most 3
        try:
            when = datetime.strptime(r["date_applied"][:10], "%Y-%m-%d").strftime("%B %Y")
        except ValueError:
            when = r["date_applied"]
        parts.append(f"{when}, online application for {r['title'].strip()}")
    return "; ".join(parts)


def _posting_blocker(ws, row, folder):
    """The posting itself rules her out (she needs H-1B sponsorship): reason string, else None."""
    wa = (ws.profile() or {}).get("work_authorization", {}) or {}
    if not str(wa.get("requires_sponsorship_now_or_future", "")).lower().startswith("y"):
        return None
    from .search import SPONSORSHIP_BLOCKERS, SPONSORSHIP_SKIP_REASON
    jd = folder / "JD.md"
    text = (jd.read_text(encoding="utf8", errors="ignore") if jd.exists() else "") + " " + \
        str((load_json(folder / "job.json", {}) or {}).get("description") or "")
    for p in SPONSORSHIP_BLOCKERS:
        m = re.search(p, text, re.I)
        if m:
            return f"{SPONSORSHIP_SKIP_REASON} ['{m.group(0)[:70]}']"
    return None


def _company_answer(ws, label):
    """Answers that are right for ONE employer only (answer_bank.json -> "company_answers": {"humana": {label: answer}}),
    e.g. a bare "If yes, please explain." that follows the sponsorship question on that employer's form."""
    co = (_CTX.get("company") or "").lower()
    if not co or not label:
        return None
    table = (load_json(ws.profile_dir / "answer_bank.json", {}) or {}).get("company_answers") or {}
    key = re.sub(" +", " ", str(label)).strip().rstrip("*").strip().lower()
    for name, answers_ in table.items():
        if co.startswith(name.lower()) or name.lower() in co:
            hit = next((v for k, v in answers_.items() if k.strip().lower() == key), None)
            if hit:
                return hit
    return None


def _answer_post(ws):
    def post(path, req):
        ca = _company_answer(ws, req.get("q", "")) if path != "/save_review" else None
        if ca:
            opts_ = [str(o) for o in (req.get("options") or [])]
            copt = next((o for o in opts_ if o.strip().lower() == ca.strip().lower()), None) or                 next((o for o in opts_ if o.strip().lower().startswith(ca.strip().lower())), None)
            return {"question": req.get("q"), "question_id": "company_answer", "status": "ok", "answer": ca, "option": copt,
                    "confidence": 0.95, "source": "user_correction", "note": "company-specific answer"}
        pd = _prior_detail(ws, req.get("q", "")) if path != "/save_review" else None
        if pd:
            return {"question": req.get("q"), "question_id": "prior_application_detail", "status": "ok", "answer": pd, "option": None,
                    "confidence": 0.95, "source": "tracker", "note": "from the tracker"}
        pa = _prior_application(ws, req.get("q", "")) if path != "/save_review" else None
        if pa:
            want = "yes" if pa[0] else "no"
            opt = next((o for o in (req.get("options") or []) if str(o).strip().lower().startswith(want)), None)
            if not opt and req.get("options"):  # "I have not previously applied" / "I have applied before"
                neg = lambda o: bool(re.search(r"\b(not|never|no|haven't|have not)\b", str(o).lower()))
                pick = [o for o in req["options"] if str(o).strip() and not answers.DECLINE_RX.search(str(o).lower())
                        and neg(o) == (want == "no")]
                opt = pick[0] if len(pick) == 1 else None
            if opt or not req.get("options"):
                return {"question": req.get("q"), "question_id": "prior_application", "status": "ok", "answer": want.capitalize(),
                        "option": opt, "confidence": 0.95, "source": "tracker", "note": f"{pa[1]} earlier application(s) to this company in the tracker"}
        if path == "/save_review":
            apps = (ws.root / "applications").resolve()
            folder = (apps / str(req.get("folder", ""))).resolve()
            if folder.parent != apps or not folder.is_dir():
                raise ValueError("unknown application folder")
            (folder / "review.json").write_text(json.dumps(req["review"], indent=1, ensure_ascii=False), encoding="utf8")
            return {"saved": str(folder / "review.json"), "fields": len(req["review"].get("fields", []))}
        res = answers.lookup(ws, req.get("q", ""), req.get("options") or None)
        # never ask for less than the posting's own minimum (Broadridge: 140000 / $125-150k on a higher range)
        return answers.apply_salary_floor(res, _CTX.get("salary_floor"), req.get("options") or None, req.get("q", ""))
    return post


_CRED = {}


def _cred_for(ws, host):
    c = load_json(ws.profile_dir / "credentials.json", {}) or {}
    tenant = (host or "").split(".")[0].lower()
    for key in ("job_sites_long", "job_sites_16"):
        used = [str(u).lower().split(" ")[0].split(".")[0] for u in ((c.get(key) or {}).get("used_on") or [])]
        if tenant and tenant in used:
            return c[key]
    return c.get("job_sites_default") or c.get("workday") or {}


# ---------------------------------------------------------------- browser
def _chrome_exe():
    cands = [os.environ.get("JH_CHROME"), shutil.which("chrome"),
             r"C:\Program Files\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
             r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", shutil.which("google-chrome"), shutil.which("chromium")]
    return next((c for c in cands if c and Path(c).exists()), None)


def _cdp_up():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2).read()
        return True
    except Exception:
        return False


def ensure_browser(ws):
    if _cdp_up():
        return True
    exe = _chrome_exe()
    if not exe:
        return False
    prof = ws.root / (".browser-apply" if SLOT == 1 else f".browser-apply-{SLOT}")
    prof.mkdir(exist_ok=True)
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    # The anti-throttle flags keep a covered/background window responsive: without them Chrome stops rendering
    # an occluded window and CDP input events / Playwright attach hang (seen 2026-12-26 on Chrome 159).
    subprocess.Popen([exe, f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={prof}", "--no-first-run",
                      "--no-default-browser-check", "--window-size=1366,900",
                      "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                      "--disable-background-timer-throttling", "about:blank"],
                     creationflags=flags, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    for _ in range(40):
        if _cdp_up():
            return True
        time.sleep(0.5)
    return False


class Run:
    """One application run: shared state + the page-script caller."""

    def __init__(self, ws, row, folder):
        self.ws, self.row, self.folder = ws, row, folder
        self.work = folder / ".apply"
        self.work.mkdir(exist_ok=True)
        self.log = []
        self.steps = []
        self.host = ""
        self.t0 = time.time()

    def note(self, s):
        self.steps.append(s)

    def page(self, script=None, goto=None, screenshot=None, timeout=600, text=None, name="step", keep=False, close=False):
        """Run one page function (file path, or `text` written to the work dir). Returns the script's result."""
        if text is None and script and SLOT > 1:
            text, name = Path(script).read_text(encoding="utf-8"), Path(script).stem  # rewritten for this slot's ports below
        if text is not None:
            script = self.work / f"_{name}.js"
            script.write_text(_slot_ports(text), encoding="utf-8")
        cmd = ["node", str(RUNNER / "run.mjs"), "--cdp", f"http://127.0.0.1:{CDP_PORT}"]
        if self.host and not goto:
            cmd += ["--host", self.host]
        if script:
            cmd += ["--script", str(script)]
        if screenshot:
            cmd += ["--screenshot", str(screenshot)]
        if close:
            cmd += ["--close"]
        env = dict(os.environ)
        for k in ("JH_GOTO", "JH_KEEP", "JH_TAB", "JH_URL"):
            env.pop(k, None)
        if goto:
            env["JH_GOTO"] = goto
        if keep:
            env["JH_KEEP"] = "1"  # same form already open in this job's tab: continue on it, do not reload
        if getattr(self, "row", None):
            env["JH_TAB"] = "jh:" + self.row["job_id"]  # one browser tab per job
            # a tab that lost its name is found by THIS job's URL, not by host (several tenants/jobs open at once)
            env["JH_URL"] = self.row.get("apply_url") or self.row.get("url") or ""
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env)
            line = (p.stdout or "").strip().splitlines()[-1] if (p.stdout or "").strip() else ""
            res = json.loads(line) if line else {"ok": False, "error": (p.stderr or "no output")[-400:]}
        except subprocess.TimeoutExpired:
            res = {"ok": False, "error": f"page script timed out after {timeout}s"}
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
        if res.get("host"):
            self.host = res["host"]
        self.log.append({"t": round(time.time() - self.t0), "name": name if text is not None else (Path(script).name if script else "goto"),
                         "ok": res.get("ok"), "path": res.get("path"), "result": res.get("result"), "error": res.get("error")})
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "page script failed")
        return res.get("result")

    def done(self, status, **kw):
        out = {"status": status, "job_id": self.row["job_id"], "company": self.row["company"], "title": self.row["title"][:80],
               "steps": self.steps, **{k: v for k, v in kw.items() if v not in (None, "", [], {})},
               "seconds": round(time.time() - self.t0)}
        logf = self.folder / "apply_log.json"
        try:
            logf.write_text(json.dumps({"result": out, "log": self.log}, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
            out["log"] = str(logf)
        except Exception:
            pass
        return out


# ---------------------------------------------------------------- script building (same templates the MCP flow used)
def _scripts(ws):
    return ws.root / ".playwright-mcp"


def _fn(path):
    s = Path(path).read_text(encoding="utf8")
    s = "\n".join(line for line in s.splitlines() if not line.lstrip().startswith("//"))
    return s.strip().rstrip(";")


def _js(s):
    return str(s).replace("\\", "\\\\").replace("'", "\\'")


def _review_script(ws, tpl, run):
    s = (_scripts(ws) / tpl).read_text(encoding="utf8")
    for k, v in (("__FOLDER__", run.folder.name), ("__COMPANY__", _js(run.row["company"])), ("__TITLE__", _js(run.row["title"])),
                 ("__JOBID__", run.row["job_id"])):
        s = s.replace(k, v)
    return s


def skill_key(s):
    """Normal form for comparing skill names (same rule as nk() in the Workday page script)."""
    return re.sub(r"[^a-z0-9+#.]+", " ", str(s or "").lower().replace("&", " and ")).strip()


def master_skills(ws):
    """Every skill name the master resume states, as skill_key()s: 'Amazon Web Services (AWS)' gives both names,
    'Argo CD / GitOps' gives 'argo cd', 'gitops' and the whole string."""
    out = set()

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
        elif isinstance(v, str) and v.strip():
            whole = v.strip()
            base = re.sub(r"\s*\([^)]*\)", "", whole).strip()
            inner = re.findall(r"\(([^)]*)\)", whole)
            for name in [whole, base] + [p for i in inner for p in re.split(r",|/", i)] + re.split(r"\s+/\s+", base):
                k = skill_key(name)
                if k and k not in ("primary", "secondary"):
                    out.add(k)
    walk((ws.master() or {}).get("skills") or {})
    return out


def _skills(folder, allowed=None):
    t = load_json(folder / "tailored.json", {}) or {}
    sk = []
    for v in (t.get("skills") or {}).values():
        for s in v:
            s = s.split(" (")[0].strip()
            if len(s) <= 30 and s not in sk and (allowed is None or skill_key(s) in allowed):
                sk.append(s)
    return sk[:12]


WD_COMBO = r"""async (page) => {
  const MYINFO = __MYINFO__;
  const EXP = __EXP__;
  const AUTO = __AUTO__;
  const ALLOWED = __ALLOWED__;   // skill names from the master resume (skill_key form)
  const REQ = __REQ__;           // skills requested for this job
  const RESUME = __RESUME__, RNAME = __RNAME__;
  const START = __START__;       // today + 14 days in the formats Workday's date boxes take
  const out = [];
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const nk = s => (s || '').toLowerCase().replace(/&/g, ' and ').replace(/[^a-z0-9+#.]+/g, ' ').trim();
  const step = async () => (await page.locator('[data-automation-id="progressBarActiveStep"]').innerText().catch(() => '')).replace(/\s+/g, ' ');
  // --- skills: Workday's closest-match list added "Go Gauges", "GCP Dataflow", "Ansible Tower", "AWS VPN". Keep only
  // pills whose name is a master-resume skill; remove a pill if this run added it or it is a fuzzy match of a requested skill.
  const skillPills = () => page.getByRole('textbox', { name: /Type to Add Skills/i }).locator('xpath=ancestor::*[@data-automation-id="multiSelectContainer"][1]').locator('[data-automation-id="selectedItem"]');
  const pillKeys = async () => { try { return (await skillPills().allInnerTexts()).map(nk); } catch (e) { return []; } };
  const skillGuard = async (before) => {
    const gone = [];
    if (!(await page.getByRole('textbox', { name: /Type to Add Skills/i }).count())) return gone;
    const pills = skillPills();
    for (let i = (await pills.count()) - 1; i >= 0; i--) {
      const t = norm(await pills.nth(i).innerText().catch(() => '')), k = nk(t);
      if (!k || ALLOWED.includes(k)) continue;
      const fuzzy = REQ.some(s => nk(s) && k !== nk(s) && k.startsWith(nk(s) + ' '));
      if (!fuzzy && before.includes(k)) continue;   // a pill the candidate had before this run: not ours to remove
      const del = pills.nth(i).locator('[data-automation-id="DELETE_charm"]');
      if (await del.count()) { await del.first().click().catch(() => {}); await page.waitForTimeout(500); gone.push(t); }
    }
    return gone;
  };
  // --- resume: verify the upload landed ("Successfully Uploaded"), retry once (LSEG left it empty)
  const resumeState = async () => {
    const items = page.locator('main [data-automation-id="file-upload-item"]');
    const n = await items.count(); const txt = norm((await items.allInnerTexts().catch(() => [])).join(' | '));
    if (!n || !txt.includes(RNAME)) return 'missing';
    if (/fail|error|uploading|in progress/i.test(txt) && !/successfully uploaded/i.test(txt)) return 'failed';
    return n === 1 ? 'ok' : 'multiple (' + n + ')';
  };
  const resumeCheck = async () => {
    let s = await resumeState();
    if (s === 'ok' || s.startsWith('multiple')) return s;
    const rg = page.getByRole('group', { name: /Resume|CV/ }).first();
    const fi = (await rg.count()) ? rg.locator('input[type=file]').first() : page.locator('main input[type=file]').first();
    if (!(await fi.count())) return s + ' (no file input)';
    await fi.setInputFiles(RESUME).catch(() => {});
    for (let w = 0; w < 10; w++) { await page.waitForTimeout(1500); s = await resumeState(); if (s === 'ok') return 'ok after retry'; }
    return s + ' after retry';
  };
  // --- start / availability dates: Workday date boxes left empty -> today + 14 days (typed MMDDYYYY into the month box)
  const fillStartDates = async () => {
    const done = [];
    for (const f of await page.locator('main [data-automation-id^="formField-"]').all()) {
      if (!(await f.isVisible().catch(() => false))) continue;
      const mo = f.locator('input[data-automation-id="dateSectionMonth-input"]').first();
      if (!(await mo.count())) continue;
      const lab = norm(await f.locator('label, legend').first().innerText().catch(() => ''));
      if (!/start|available|availability|begin|join|commence/i.test(lab) || /end date|expir|graduat|birth|signature|today/i.test(lab)) continue;
      const dy = f.locator('input[data-automation-id="dateSectionDay-input"]').first(), yr = f.locator('input[data-automation-id="dateSectionYear-input"]').first();
      const hasDay = (await dy.count()) > 0;
      const vals = [await mo.inputValue().catch(() => ''), hasDay ? await dy.inputValue().catch(() => '') : 'x', await yr.inputValue().catch(() => '')];
      if (vals.every(v => norm(v))) continue;   // complete date already there
      if (await yr.count()) { await yr.focus(); for (let k = 0; k < 5; k++) await page.keyboard.press('Backspace'); }
      if (hasDay) { await dy.focus(); for (let k = 0; k < 3; k++) await page.keyboard.press('Backspace'); }
      await mo.focus(); for (let k = 0; k < 3; k++) await page.keyboard.press('Backspace');
      await page.keyboard.type(hasDay ? START.mmddyyyy : START.mmyyyy, { delay: 40 });
      await page.keyboard.press('Tab'); await page.waitForTimeout(200);
      done.push(lab.replace(/\*$/, '').slice(0, 60) + ' = ' + (hasDay ? START.mdy : START.my));
    }
    return done;
  };
  // wd_auto clicks Next itself, step after step: fill the date boxes of each step right before its Next click
  const datesLog = [];
  const autoPage = new Proxy(page, { get(t, p) {
    if (p === 'locator') return (sel, ...a) => {
      const loc = t.locator(sel, ...a);
      if (!String(sel).includes('pageFooterNextButton')) return loc;
      return new Proxy(loc, { get(l, q) {
        if (q === 'click') return async (...x) => { const d = await fillStartDates().catch(() => []); datesLog.push(...d); return l.click(...x); };
        const v = Reflect.get(l, q); return typeof v === 'function' ? v.bind(l) : v; } });
    };
    const v = Reflect.get(t, p); return typeof v === 'function' ? v.bind(t) : v; } });
  const next = async () => { await page.keyboard.press('Escape').catch(() => {}); await page.evaluate(() => document.querySelector('[data-automation-id="pageFooterNextButton"]').click()); await page.waitForTimeout(6500); const e = await page.locator('[data-automation-id="errorMessage"]:visible').allInnerTexts(); if (e.length) out.push('ERRORS after next: ' + e.join(' | ')); return !e.length; };
  if (/My Information/.test(await step())) { const r = await MYINFO(page); out.push('MYINFO: ' + r.join('; ')); if (r.some(x => /^(NOT SET|SOURCE NOT SET|EMPTY REQUIRED: (?!none))/.test(x))) return out.join('\n'); if (!(await next())) return out.join('\n'); }
  if (/My Experience/.test(await step())) { const before = await pillKeys(); let r = await EXP(page);
    const rc = await resumeCheck(); out.push('RESUME CHECK: ' + rc);
    if (/^ok/.test(rc)) r = r.filter(x => !/^(ATTACHMENTS NOT SET|RESUME UPLOAD FAILED)/.test(x));
    else if (!r.some(x => /^(ATTACHMENTS NOT SET|RESUME UPLOAD FAILED)/.test(x))) r.push('RESUME UPLOAD FAILED: ' + rc);
    const gone = await skillGuard(before); if (gone.length) out.push('SKILLS REMOVED (not in the master resume): ' + gone.join(', '));
    out.push('EXP: ' + r.join('; ')); if (r.some(x => /NOT (SET|FOUND)|FAILED/.test(x))) return out.join('\n');
    if (!(await next()) || /My Experience/.test(await step())) {
      // a saved draft already holds the website links: Workday then rejects the same links typed again
      // ("You can't add duplicate website URLs", TD and Nasdaq). Remove the typed rows and continue; the saved ones stay.
      const dup = (await page.locator('[data-automation-id="errorMessage"]:visible, [role=alert]:visible, [data-automation-id*="error" i]:visible').allInnerTexts()).some(t => /duplicate website/i.test(t));
      if (!dup) return out.join('\n');
      for (let k = 0; k < 6; k++) { const d = page.locator('[role=group][aria-labelledby^="Websites-"] button:has-text("Delete")').first(); if (!(await d.count())) break; await d.evaluate(e => e.click()); await page.waitForTimeout(1200); }
      out.push('removed website rows already saved in the draft');
      if (!(await next())) return out.join('\n');
    } }
  // required tick-box groups (CheckboxGroup fieldsets), which wd_auto does not handle: answer from the bank (TD, Humana)
  for (const fs of await page.locator('fieldset[data-automation-id$="-CheckboxGroup"]').all()) {
    if (await fs.locator('input:checked').count()) continue;
    const legend = (await fs.locator('xpath=ancestor::fieldset[1]/legend').innerText().catch(() => '')).replace(/\s+/g, ' ').replace(/\*\s*$/, '').trim();
    const labs = await fs.locator('label').all(); const ot = [];
    for (const x of labs) ot.push((await x.innerText()).replace(/\s+/g, ' ').trim());
    if (!legend || !ot.length) continue;
    let a = {}; try { a = await (await page.request.post('http://127.0.0.1:47615/lookup', { data: { q: legend, options: ot } })).json(); } catch (e) {}
    let k = a.status === 'ok' && a.option ? ot.indexOf(a.option) : -1;
    if (k < 0 && a.status === 'ok' && /^no$/i.test(String(a.answer || ''))) k = ot.findIndex(t => /^(no|none of the above)$/i.test(t));
    if (k >= 0) { await labs[k].click(); await page.waitForTimeout(400); out.push('CHECKGROUP: ' + legend.slice(0, 60) + ' => ' + ot[k]); }
    else out.push('CHECKGROUP NEEDS ANSWER: ' + legend.slice(0, 120) + ' [' + ot.join(' | ') + ']');
  }
  { const d = await fillStartDates().catch(() => []); datesLog.push(...d); }
  let auto = await AUTO(autoPage);
  if (/\nERRORS: /.test('\n' + auto)) {   // a required date the pre-Next fill could not see: fill it and continue once
    const d = await fillStartDates().catch(() => []);
    if (d.length) { datesLog.push(...d); auto += '\n' + await AUTO(autoPage); }
  }
  if (datesLog.length) out.push('START DATE: ' + datesLog.join('; '));
  out.push('AUTO: ' + auto);
  return out.join('\n');
}"""


WD_ERRORS = r"""async (page) => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  const errs = (await page.locator('[data-automation-id="errorMessage"]:visible, [role=alert]:visible, [data-automation-id*="error" i]:visible').allInnerTexts()).map(norm).filter(Boolean);
  const step = norm(await page.locator('[data-automation-id="progressBarActiveStep"]').innerText().catch(() => ''));
  return JSON.stringify({ step, errors: [...new Set(errs)].map(e => e.slice(0, 260)).slice(0, 8) });
}"""


def _wd_combo(ws, run):
    sd = _scripts(ws)
    exp_tpl = ws.root / "scripts" / "workday_experience.js"
    pdf = str(run.resume).replace("\\", "/")
    allowed = master_skills(ws)
    req = _skills(run.folder, allowed if allowed else None)
    exp = exp_text(exp_tpl.read_text(encoding="utf8"), ws.master() or {}).replace("__RESUME__", pdf).replace("__SKILLS__", json.dumps(req))
    tmp = run.work / "_exp.js"
    tmp.write_text(exp, encoding="utf8")
    return wd_combo_text(_fn(sd / "wd_myinfo.js"), _fn(tmp), _fn(sd / "wd_auto.js"), sorted(allowed), req, pdf)


WD_WE_ANCHOR = "const WE = await pick(['Work Experience', 'Work History (Optional)', 'Work History']);"
# Section titles differ per tenant ("Professional Experience" at NextGen was read as "no work-experience section"):
# known names first, then any section group whose accessible name says experience / work / employment history.
WD_WE_FIND = r"""const WE = await (async () => {
    for (const n of ['Work Experience', 'Work History (Optional)', 'Work History']) if (await page.getByRole('group', { name: n, exact: true }).count()) return n;
    const names = await page.locator('main [role=group], main fieldset').evaluateAll(gs => gs.map(g => {
      const ids = (g.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
      const lab = ids.map(i => (document.getElementById(i) || {}).textContent || '').join(' ') || g.getAttribute('aria-label') || ((g.querySelector('legend') || {}).textContent || '');
      return { name: lab.replace(/\s+/g, ' ').trim(), auto: (g.getAttribute('data-automation-id') || '') + ' ' + ids.join(' ') };
    }));
    const ok = n => n && !/\d$/.test(n) && !/education|skill|language|website|social|certif|resume/i.test(n);
    const hit = names.find(g => ok(g.name) && /^(professional |work |employment |relevant )?(experience|history|employment history)( \(optional\))?$/i.test(g.name))
      || names.find(g => ok(g.name) && /work.?experience|workexperience|work.?history|employment/i.test(g.auto))
      || names.find(g => ok(g.name) && /\b(experience|employment history|work history)\b/i.test(g.name));
    return hit ? hit.name : 'Work Experience';
  })();"""


def exp_text(src, master):
    """workday_experience.js with the plugin's fixes: (1) find the work-experience section whatever its title, (2) every
    job's location comes from master_resume.json (the script / a saved draft held stale ones: Vel True 'Clanton, Alabama').
    No-op for anchors that are not found."""
    if WD_WE_ANCHOR in src:
        src = src.replace(WD_WE_ANCHOR, WD_WE_FIND, 1)
    key = lambda c: re.sub(r"[^a-z0-9]", "", re.split(r"\(|,| llc| inc", str(c or "").lower())[0])
    locs = {key(e.get("company")): str(e.get("location") or "") for e in (master.get("experience") or []) if e.get("location")}

    def fix(m):
        loc = locs.get(key(m.group(2)))
        return m.group(1) + _js(loc) + m.group(3) if loc else m.group(0)
    return re.sub(r"(\{\s*t:\s*'[^']*',\s*c:\s*'((?:[^'\\]|\\.)*)',\s*l:\s*')(?:[^'\\]|\\.)*(')", fix, src)


def start_formats(days=14):
    """Today + `days` in the shapes the page scripts type: Workday MMDDYYYY / MMYYYY, display M/D/Y, ISO."""
    return {"mmddyyyy": answers.start_date(days, "%m%d%Y"), "mmyyyy": answers.start_date(days, "%m%Y"),
            "mdy": answers.start_date(days, "%m/%d/%Y"), "my": answers.start_date(days, "%m/%Y"),
            "iso": answers.start_date(days, "%Y-%m-%d")}


def wd_combo_text(myinfo, exp, auto, allowed, req, resume_path):
    """WD_COMBO with its page functions and data filled in (plain replace: the scripts may contain '%')."""
    vals = {"__MYINFO__": myinfo, "__EXP__": exp, "__AUTO__": auto, "__ALLOWED__": json.dumps(list(allowed)),
            "__REQ__": json.dumps(list(req)), "__RESUME__": json.dumps(resume_path),
            "__RNAME__": json.dumps(resume_path.replace("\\", "/").split("/")[-1]), "__START__": json.dumps(start_formats())}
    s = WD_COMBO
    for k in ("__ALLOWED__", "__REQ__", "__RESUME__", "__RNAME__", "__START__", "__MYINFO__", "__EXP__", "__AUTO__"):
        s = s.replace(k, vals[k], 1)
    return s


def _needs(text):
    m = re.search(r"NEEDS_USER: (\[.*\])", text or "")
    if not m:
        return []
    try:
        qs = json.loads(m.group(1))
    except Exception:
        return [{"q": m.group(1)[:600]}]
    return [{k: (v[:12] if isinstance(v, list) else (v[:300] if isinstance(v, str) else v)) for k, v in q.items() if v not in (None, "", [])} for q in qs]


def _needs_done(run, questions=None, **kw):
    """needs_answers, except essay questions: those go to needs_claude with the question text (Claude writes them from
    master_resume.json and records them as claude_from_master for this employer, then reruns apply)."""
    questions = list(questions or [])
    essays, rest = [], []
    for q in questions:
        lab = str(q.get("q") or "")
        st = q.get("status")
        if st == answers.ESSAY or (st in (None, answers.ASK) and not q.get("options") and lab and
                                   answers.lookup(run.ws, lab).get("status") == answers.ESSAY):
            essays.append({"q": lab[:600], **({"required": q["required"]} if "required" in q else {})})
        else:
            rest.append(q)
    if essays and not rest and not kw.get("errors"):
        kw.pop("how", None)
        return run.done("needs_claude", detail=f"{len(essays)} essay question(s): write truthful answers from master_resume.json, "
                        f"record_answer(..., source='claude_from_master', company='{run.row['company']}'), then run apply again",
                        essays=essays, **kw)
    return run.done("needs_answers", questions=rest, **({"essays": essays} if essays else {}), **kw)


def _ticked(text):
    return [m.strip()[:120] for m in re.findall(r"TICKED \(standing consent\): ([^\n]+)", text or "")]


def _tail(text, n=700):
    lines = [ln for ln in (text or "").splitlines() if re.search(r"NOT SET|NOT FOUND|FAILED|ERRORS(?!: none)|EMPTY REQUIRED: (?!none)|NOT SELECTED|STEP:|not handled", ln)]
    return " | ".join(ln.strip()[:240] for ln in lines)[-n:] or (text or "")[-n:]


# ---------------------------------------------------------------- final check + submit (shared)
def _repair_review(review):
    """A question followed by an explanation paragraph is read as label=question, value=paragraph (Salesforce
    export-control question, 2026-11-16). The real answer is the next line of the page text: use it."""
    sq = lambda x: re.sub(r"\s+", " ", str(x or "").replace(chr(160), " ")).strip()
    lines = [sq(ln) for ln in str(review.get("page_text") or "").splitlines()]
    lines = [ln for ln in lines if ln]
    fixed = 0
    # A wrapper element is sometimes read as one extra field whose label is "<question>* <answer>" and whose value is
    # the NEXT question with its answer (Nordstrom 2026-11-24). The real pair exists as its own field: drop the merged one.
    flds = review.get("fields") or []
    keep = []
    for f in flds:
        lab = sq(f.get("label"))
        merged = any(g is not f and sq(g.get("label")) and lab.startswith(sq(g.get("label"))) and len(lab) > len(sq(g.get("label")))
                     and sq(lab[len(sq(g.get("label"))):]).lstrip("* ").strip() == sq(g.get("value")) for g in flds)
        if merged:
            fixed += 1
        else:
            keep.append(f)
    if fixed:
        review["fields"] = keep
    for f in review.get("fields") or []:
        v = sq(f.get("value"))
        if len(v) < 100 or not (v.endswith("*") or v.endswith(".") or v.endswith("?")):
            continue
        i = next((k for k, ln in enumerate(lines) if ln == v or (len(v) > 60 and ln.startswith(v[:60]))), -1)
        if 0 <= i < len(lines) - 1 and len(lines[i + 1]) < 120:
            f["value"] = lines[i + 1]
            f["required"] = bool(f.get("required")) or v.endswith("*")
            fixed += 1
    # The last question of a step is sometimes paired with the NEXT step's heading ("Voluntary Disclosures") as its
    # value (S&P Global 2026-11-24). The real answer is the line that follows the question in the page text.
    heads = {"voluntary disclosures", "self identify", "review", "my information", "my experience", "application questions"}
    for f in review.get("fields") or []:
        if sq(f.get("value")).lower() not in heads:
            continue
        lab = sq(f.get("label")).rstrip("*").strip()
        i = next((k for k, ln in enumerate(lines) if ln.rstrip("*").strip() == lab), -1)
        if 0 <= i < len(lines) - 1 and sq(lines[i + 1]).lower() not in heads:
            f["value"] = lines[i + 1]
            fixed += 1
    return fixed


def _final_check(ws, run):
    review = load_json(run.folder / "review.json", None)
    if not review:
        return None, ["review.json was not written"]
    if _repair_review(review):
        (run.folder / "review.json").write_text(json.dumps(review, indent=1, ensure_ascii=False), encoding="utf8")
    floor = _CTX.get("salary_floor")
    if floor:  # the desired salary was raised to the posting's minimum: that is the expected value now
        base = answers._num(str(((ws.profile() or {}).get("job_preferences") or {}).get("desired_salary_answer") or ""))
        if not base or floor > base[0]:
            review["desired_salary"] = str(floor)
            for f in review.get("fields") or []:
                if (answers.match_question(f.get("label") or "") or {}).get("id") == "desired_salary" and answers.equivalent(str(f.get("value") or ""), str(floor)):
                    review.setdefault("verified_overrides", {})[f["label"]] = {"value": f["value"], "source": f"posting minimum salary {floor:,}"}
    for f in review.get("fields") or []:  # tracker-backed facts are verified here, not in the answer bank
        ca = _company_answer(ws, f.get("label"))
        if ca and str(f.get("value") or "").strip() == ca.strip():
            review.setdefault("verified_overrides", {})[f["label"]] = {"value": f["value"], "source": "answer bank: company-specific answer"}
        pd = _prior_detail(ws, f.get("label"))
        if pd and str(f.get("value") or "").strip() == pd:
            review.setdefault("verified_overrides", {})[f["label"]] = {"value": f["value"], "source": "tracker: last application to this company"}
        pa = _prior_application(ws, f.get("label"))
        v = str(f.get("value") or "").strip().lower()
        if pa and v.startswith("yes" if pa[0] else "no"):
            review.setdefault("verified_overrides", {})[f["label"]] = {"value": f["value"], "source": f"tracker: {pa[1]} earlier application(s) to this company"}
    res = answers.final_review(ws, review)
    probs = list(res.get("problems") or [])
    if res.get("hand_to_user"):
        probs.append("HAND TO USER (never auto-answered): " + "; ".join(str(x)[:200] for x in res["hand_to_user"]))
    return res, probs


def _already_confirmed(ws, run):
    """The user may have submitted this form by hand a moment ago (Upgrade 2026-11-23 was sent twice): if a
    confirmation email for the company just arrived, record it and do not submit again."""
    try:
        from . import mail_verify
        # one confirmation is expected for every application to this company already recorded today (max 2 a day);
        # only an extra one means this very form was just submitted by hand
        known = sum(1 for r in ws.load_tracker() if r["company"] == run.row["company"] and r["job_id"] != run.row["job_id"]
                    and r["status"] == "applied" and r.get("date_applied") == today())
        if mail_verify.recent_confirmation(ws, run.row.get("company") or "") <= known:
            return None
    except Exception:
        return None
    note = (run.row.get("notes") or "").strip()
    ws.set_fields(run.row["job_id"], status="applied", submitted_by="vaishnavi",
                  notes=(note + " | " if note else "") + "confirmation email already received " + today() + " - not submitted again by the runner")
    return run.done("applied", detail="a confirmation email for this company arrived in the last hours: already submitted, not sent again")


def _mark_applied(ws, run, extra=""):
    shots = run.folder / "screenshots"
    shots.mkdir(exist_ok=True)
    try:
        run.page(screenshot=shots / "submitted_confirmation.png", name="shot", close=True)  # done: free the tab
    except Exception:
        pass
    note = (run.row.get("notes") or "").strip()
    add = "submitted by apply runner " + today() + (" - " + extra if extra else "")
    ws.set_fields(run.row["job_id"], status="applied", submitted_by="claude", notes=(note + " | " if note else "") + add)


# ---------------------------------------------------------------- Workday
_URL = {}


def _reset_password(ws, run, sd, url):
    """Forgot-password flow: request the mail, read the reset link from her mailbox (served to the page script over
    127.0.0.1, never logged), set this tenant's saved password, go back to the application. One try per run."""
    from . import mail_verify
    run.reset_done = True
    run.page(goto=url, name="back to sign-in")
    r = run.page(RUNNER / "wd_forgot.js") or {}
    if not isinstance(r, dict) or r.get("state") == "error" or r.get("captcha"):
        run.reset_note = "forgot-password form: " + str(r)[:160]
        return False
    hit = mail_verify.find_verification(ws, 6, ".".join(run.host.split(".")[:2]), "", 180, log=lambda *a: None) or {}
    link = hit.get("value") if hit.get("type") == "link" else None
    if not link or "passwordreset" not in link.lower().replace("-", "").replace("_", ""):
        run.reset_note = "no password-reset mail within 3 min"
        return False
    _URL.update(url=link)
    _serve(URL_PORT, _json_handler(get=lambda p: dict(_URL)))
    r = run.page(sd / "wd_reset.js", name="reset") or {}
    _URL.update(url="")
    ok = isinstance(r, dict) and r.get("state") == "password_reset_done"
    run.note("password reset: " + (str(r.get("state")) if isinstance(r, dict) else "unclear"))
    run.reset_note = str(r)[:160]
    if ok:
        run.page(goto=url, name="back to application")
    return ok


def _apply_url(u):
    u = (u or "").split("?")[0].rstrip("/")
    return u if u.endswith("/apply") or "/apply/" in u else u + "/apply"


def workday(ws, run, submit):
    sd = _scripts(ws)
    url = _apply_url(run.row.get("apply_url") or run.row.get("url"))
    run.host = url.split("/")[2]
    cred = _cred_for(ws, run.host)
    if not cred.get("email"):
        return run.done("error", detail="no job-site credentials in profile/credentials.json")
    # Workday answers 429 when jobs come too fast: >= workday_min_gap_seconds (default 60) between two Workday jobs
    gap = float((ws.cfg("search", {}) or {}).get("workday_min_gap_seconds") or throttle.DEFAULT_GAP)
    waited = throttle.wait_turn(ws, "workday", gap, job=run.row["job_id"])
    if waited:
        run.note(f"waited {round(waited)}s (Workday spacing)")
    _CRED.update(e=cred["email"], p=cred["password"])  # one server for the whole process; each job swaps in its own login
    _serve(CRED_PORT, _json_handler(get=lambda p: dict(_CRED)))

    # A rerun continues where the form stands (Vaishnavi 2026-12-03: "it has been filling the same page 5-10 times"):
    # if this job's tab already shows an application step, do not reload it - a reload throws away the answers on a
    # page whose questions appear one at a time, and every one of them is then typed again.
    cur = run.page(RUNNER / "wd_state.js") or {}
    resume = bool(isinstance(cur, dict) and cur.get("step") and not cur.get("broken") and not cur.get("password_form")
                  and not cur.get("submitted") and not cur.get("not_found"))
    if resume:
        run.note("continuing on the open page: " + str(cur.get("step"))[:60])

    # 0. is the posting still there?
    s0 = cur if resume else {}
    if not resume:
        run.page(goto=url, name="open posting")
        s0 = run.page(RUNNER / "wd_state.js") or {}
    for k in range(2):  # 429 "Too Many Requests": back off (30 s, 60 s) and reload; then give up for now
        if not s0.get("rate_limited"):
            break
        t = throttle.backoff_seconds(k + 1)
        run.note(f"Workday 429: waiting {round(t)}s")
        time.sleep(t)
        run.page(goto=url, name="open posting (after 429)")
        s0 = run.page(RUNNER / "wd_state.js") or {}
    if s0.get("rate_limited"):
        return run.done("rate_limited", detail="Workday answers 429 Too Many Requests; try this job later")
    if s0.get("not_found"):
        ws.set_fields(run.row["job_id"], status="closed", notes=((run.row.get("notes") or "") + " | posting closed (checked " + today() + ")").strip(" |"))
        return run.done("closed", detail="the posting no longer exists on the company site")

    # 1. sign in (create the account + verify by email when the tenant is new)
    state = {}
    for attempt in range(4):
        if resume:
            break  # already signed in and on a step
        state = run.page(sd / "wd_auth.js", goto=url if attempt == 0 else None) or {}
        st = state.get("state") if isinstance(state, dict) else None
        run.note(f"auth: {st}")
        if st == "signed_in":
            break
        if st == "verification_sent" and os.environ.get("JH_FORCE_RESET") and not run.__dict__.get("reset_done"):
            # tenants where sign-in only works right after a reset (Humana): skip the activation-mail wait
            if _reset_password(ws, run, sd, url):
                continue
            return run.done("needs_claude", detail="forced password reset did not complete: " + str(run.__dict__.get("reset_note", ""))[:200], auth=st)
        if st == "verification_sent":
            from . import mail_verify
            r = mail_verify.find_verification(ws, 15, ".".join(run.host.split(".")[:2]), "", 180, log=lambda *a: None) or {}
            if r.get("type") == "link" and r.get("value"):
                run.page(goto=r["value"], name="open activation link")
                run.note("account verified by email link")
                run.page(goto=url, name="back to application")
                continue
            # no activation mail = the account already exists with another password (CLAUDE.md Workday step 4)
            if not run.__dict__.get("reset_done") and _reset_password(ws, run, sd, url):
                continue
            return run.done("needs_claude", detail="account created but no activation link found in Gmail within 3 min, and the password reset did not complete: " + str(run.__dict__.get("reset_note", ""))[:200], auth=st)
        if st in ("captcha", "needs_user_checkbox"):
            return run.done("blocked", detail=state.get("detail") or st, auth=st)
        if st == "account_exists_wrong_password" and not run.__dict__.get("reset_done") and _reset_password(ws, run, sd, url):
            continue
        if st == "account_exists_wrong_password":
            return run.done("needs_claude", detail="account exists with a different password: run the password-reset flow (CLAUDE.md Workday step 4), then run apply again", auth=st)
        if attempt:
            return run.done("needs_claude", detail="sign-in unclear: " + str(state.get("detail") or state)[:300], auth=st)
    else:
        return run.done("needs_claude", detail="could not sign in after 3 tries", auth=str(state)[:200])

    # 2. get onto the application steps
    s = run.page(RUNNER / "wd_state.js") or {}
    for _ in range(2):  # Workday's own "Something went wrong - please refresh" page (Salesforce 2026-11-16): reload and retry
        if not s.get("broken"):
            break
        run.note("workday error page: refreshed")
        time.sleep(5)
        run.page(sd / "wd_auth.js", goto=url, name="refresh")
        s = run.page(RUNNER / "wd_state.js") or {}
    if s.get("broken"):
        return run.done("error", detail="Workday shows 'Something went wrong - please refresh' even after two reloads; try again later")
    if s.get("already_applied"):
        return run.done("needs_claude", detail="Workday says an application already exists for this job - check Candidate Home, then set the tracker")
    if not s.get("step") and not s.get("submitted"):
        run.page(sd / "wd_auth.js", goto=url + "/applyManually", name="open form")
        s = run.page(RUNNER / "wd_state.js") or {}
    if not s.get("step"):
        return run.done("needs_claude", detail="signed in but the application form did not open" + (" (posting closed?)" if s.get("not_found") else ""), state=s)

    # 3. fill every step up to Review
    text = ""
    for _ in range(3):
        text = run.page(text=_wd_combo(ws, run), name="fill", timeout=900) or ""
        text = text if isinstance(text, str) else json.dumps(text)
        for ln in re.findall(r"STEP: ([^\n]+)", text):
            run.note("step: " + ln.strip()[:40])
        if "AT REVIEW" in text or _needs(text) or re.search(r"NOT SET|NOT FOUND|FAILED|ERRORS(?!: none)|EMPTY REQUIRED: (?!none)|CLICKED BUT NOT SELECTED", text):
            break
    page_errors = []
    if "AT REVIEW" not in text and not _needs(text):
        # stuck: read what the page itself says is wrong (Vaishnavi 2026-12-03: "refreshing the page without reading the errors")
        pe = run.page(text=WD_ERRORS, name="errors") or {}
        page_errors = (pe.get("errors") if isinstance(pe, dict) else None) or []
        if page_errors:
            run.note("page errors: " + " | ".join(page_errors)[:300])
    ticked = _ticked(text)
    if _needs(text):
        return _needs_done(run, questions=_needs(text), consents_ticked=ticked,
                        how="record each answer (record_answer / `jobhunter record`), then run apply again - it resumes on this step")
    if "AT REVIEW" not in text:
        return run.done("needs_claude", detail=_tail(text), page_errors=page_errors, consents_ticked=ticked)

    # 4. read back the Review page and run the final check
    rv = run.page(text=_review_script(ws, "wd_review.js", run), name="review") or {}
    res, probs = _final_check(ws, run)
    if probs:
        return run.done("final_check_failed", problems=[p[:300] for p in probs][:12], consents_ticked=ticked)
    files = (rv.get("files") if isinstance(rv, dict) else None) or []
    table = [f"{r['field'][:60]} = {str(r['value'])[:50]}" for r in (res.get("summary_table") or [])][:40]
    if not submit:
        run.page(screenshot=run.folder / "review_before_submit.png", name="shot")
        return run.done("ready", files=files, consents_ticked=ticked, attestations=res.get("user_must_tick"), summary=table,
                        detail="final check passed; stopped before Submit (--no-submit)")

    # 5. submit + confirm
    done = _already_confirmed(ws, run)
    if done:
        return done
    sb = run.page(RUNNER / "wd_submit.js") or {}
    if sb.get("submitted"):
        _mark_applied(ws, run)
        return run.done("applied", files=files, consents_ticked=ticked, attestations=res.get("user_must_tick"), fields_checked=len(table))
    if sb.get("captcha"):
        return run.done("blocked", detail="captcha on submit", consents_ticked=ticked)
    return run.done("needs_claude", detail="clicked Submit but no confirmation page: " + json.dumps(sb)[:400], consents_ticked=ticked)


def precheck(ws, row):
    """Before spending anything on tailoring: open the posting in the apply browser. Returns {open, closed, jd}.
    (Workday's JSON endpoints answer 429/403 to scripts, so this goes through the real browser.)"""
    url = (row.get("apply_url") or row.get("url") or "").split("?")[0]
    if detect_ats(url) != "workday":
        return {"open": True, "closed": False, "jd": ""}
    url = re.sub(r"/apply(/.*)?$", "", url.rstrip("/"))
    if not ensure_browser(ws):
        return {"open": True, "closed": False, "jd": ""}
    throttle.wait_turn(ws, "workday", float((ws.cfg("search", {}) or {}).get("workday_min_gap_seconds") or throttle.DEFAULT_GAP), job=row.get("job_id", ""))
    env = dict(os.environ, JH_GOTO=url)
    try:
        p = subprocess.run(["node", str(RUNNER / "run.mjs"), "--cdp", f"http://127.0.0.1:{CDP_PORT}", "--script", str(RUNNER / "wd_posting.js")],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
        res = json.loads((p.stdout or "").strip().splitlines()[-1]).get("result") or {}
        return res if isinstance(res, dict) else {"open": True, "closed": False, "jd": ""}
    except Exception:
        return {"open": True, "closed": False, "jd": ""}


# ---------------------------------------------------------------- Greenhouse
GH_ANCHOR = "      const role = await el.getAttribute('role');"
GH_OPTIONAL_DATES = r"""      // optional date parts (education "Start date year" ...): leave blank, never guess years (2016 was typed, Dec 2026);
      // fill them only when the form requires them
      if (/^(start|end) date (month|year)$|^(start|end) (month|year)$|^graduation (month|year|date)$|^(year|month) (started|ended|graduated)$/i.test(lab)) {
        const req = (await el.evaluate(e => e.required || e.getAttribute('aria-required') === 'true').catch(() => false)) || /\*\s*$/.test(await l.innerText());
        if (!req) { (out.skipped = out.skipped || []).push(lab + ' (optional date left blank)'); continue; }
      }
"""


GH_TICK_OLD = "a.status === 'ok' && /^(checked|yes|true)$/i.test(String(a.answer)) && a.source !== 'claude_default'"
GH_TICK_NEW = "a.status === 'ok' && (a.tick || (/^(checked|yes|true)$/i.test(String(a.answer)) && a.source !== 'claude_default'))"


def gh_fill_text(src):
    """The workspace's gh_fill.js with the plugin's guards inserted (no-op when the anchor line is not found):
    optional dates left blank; consent / acknowledgement boxes ticked when the answer server says tick (consent_policy)."""
    if GH_ANCHOR in src and "optional date left blank" not in src:
        src = src.replace(GH_ANCHOR, GH_OPTIONAL_DATES + GH_ANCHOR, 1)
    src = src.replace(GH_TICK_OLD, GH_TICK_NEW)
    return src


def greenhouse(ws, run, submit):
    sd = _scripts(ws)
    url = run.row.get("apply_url") or run.row.get("url")
    run.host = url.split("/")[2]
    fill = gh_fill_text((sd / "gh_fill.js").read_text(encoding="utf8")).replace("__RESUME__", str(run.resume).replace("\\", "/")) \
        .replace("__COVER__", str(run.cover).replace("\\", "/") if run.cover else "")
    direct = run.work / "_gh_direct_url.txt"
    if direct.exists():  # a rerun: go straight to the form already open in this job's tab (no reload, no refill)
        url = direct.read_text(encoding="utf8").strip() or url
    r = run.page(text=fill, goto=url, name="fill", timeout=600, keep=True) or {}
    # some boards redirect the job link to the company's own careers page, where the form sits in a frame
    # (PathAI, SambaNova, Oscar Health): open Greenhouse's direct form for the same job instead
    m = re.match("gh:([^:]+):([0-9]+)$", run.row.get("job_id") or "") or re.search("greenhouse[.]io/([^/?]+)/jobs/([0-9]+)", url)
    if isinstance(r, dict) and not r.get("filled") and m and "embed/job_app" not in url:
        url = f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
        run.note("job link redirects to the company site: using the direct Greenhouse form")
        direct.write_text(url, encoding="utf8")
        r = run.page(text=fill, goto=url, name="fill", timeout=600, keep=True) or {}
    if not isinstance(r, dict):
        return run.done("needs_claude", detail="unexpected fill output: " + str(r)[:300])
    run.note(f"filled {len(r.get('filled') or [])} fields")
    needs = [{k: (v[:12] if isinstance(v, list) else v) for k, v in q.items() if v not in (None, "", [])} for q in (r.get("needs_user") or [])]
    if needs or r.get("errors"):
        return _needs_done(run, questions=needs, errors=[str(e)[:160] for e in (r.get("errors") or [])][:8],
                        how="record answers (or fill the checkbox groups listed as FIELDSET in the browser), then run apply again")
    rv = run.page(text=_review_script(ws, "gh_review.js", run), name="review") or {}
    res, probs = _final_check(ws, run)
    if isinstance(rv, dict) and rv.get("empty_required"):
        probs.append("empty required fields: " + "; ".join(rv["empty_required"])[:300])
    if probs:
        return run.done("final_check_failed", problems=[p[:300] for p in probs][:12])
    table = [f"{x['field'][:60]} = {str(x['value'])[:50]}" for x in (res.get("summary_table") or [])][:40]
    if not submit:
        run.page(screenshot=run.folder / "review_before_submit.png", name="shot")
        return run.done("ready", files=rv.get("files") if isinstance(rv, dict) else None, summary=table,
                        detail="final check passed; stopped before Submit (--no-submit)")
    done = _already_confirmed(ws, run)
    if done:
        return done
    sb = run.page(RUNNER / "gh_submit.js") or {}
    if sb.get("needs_code") and not sb.get("submitted"):
        # Greenhouse emails a security code after Submit (her decision 2026-11-23: read it from her mailbox and enter it)
        from . import mail_verify
        try:
            code = mail_verify.find_greenhouse_code(ws, run.row.get("company") or "", since_minutes=30, wait_seconds=150)
        except Exception as e:
            code = None
            run.note("security code mail lookup failed: " + type(e).__name__)
        if code:
            run.note("security code received by email and entered")
            sb = run.page(text=(RUNNER / "gh_code.js").read_text(encoding="utf8").replace("__CODE__", _js(code)), name="code") or {}
            try:
                (run.work / "_code.js").unlink()
            except Exception:
                pass
    if sb.get("submitted"):
        _mark_applied(ws, run)
        return run.done("applied", fields_checked=len(table))
    if sb.get("captcha"):
        return run.done("blocked", detail="captcha on submit")
    return run.done("needs_claude", detail=("email security code requested: " if sb.get("needs_code") else "submit not confirmed: ") + json.dumps(sb)[:400])


# ---------------------------------------------------------------- Ashby
def _contact(ws):
    prof = ws.profile() or {}
    c = prof.get("contact") or prof.get("personal") or prof
    name = c.get("full_name") or c.get("name") or " ".join(x for x in (c.get("first_name"), c.get("last_name")) if x)
    return name or "", c.get("email") or ""


def ashby(ws, run, submit):
    """Single-page Ashby form (jobs.ashbyhq.com/<org>/<job>/application). Same stages as Greenhouse."""
    url = (run.row.get("apply_url") or run.row.get("url") or "").split("?")[0].rstrip("/")
    if not url.endswith("/application"):
        url += "/application"
    run.host = url.split("/")[2]
    name, email = _contact(ws)
    if not name or not email:
        return run.done("error", detail="name/email not found in profile.json (contact)")
    fill = (RUNNER / "ash_fill.js").read_text(encoding="utf8").replace("__RESUME__", str(run.resume).replace(chr(92), "/"))         .replace("__COVER__", str(run.cover).replace(chr(92), "/") if run.cover else "").replace("__NAME__", _js(name)).replace("__EMAIL__", _js(email)) \
        .replace("__START_MDY__", start_formats()["mdy"]).replace("__START_ISO__", start_formats()["iso"])
    r = run.page(text=fill, goto=url, name="fill", timeout=600, keep=True) or {}
    if not isinstance(r, dict):
        return run.done("needs_claude", detail="unexpected fill output: " + str(r)[:300])
    run.note(f"filled {len(r.get('filled') or [])} fields")
    needs = [{k: (v[:12] if isinstance(v, list) else v) for k, v in q.items() if v not in (None, "", [])} for q in (r.get("needs_user") or [])]
    if needs or r.get("errors"):
        return _needs_done(run, questions=needs, errors=[str(e)[:160] for e in (r.get("errors") or [])][:8],
                        how="record answers, then run apply again: it continues on the open form")
    rev = (RUNNER / "ash_review.js").read_text(encoding="utf8")
    for k, v in (("__FOLDER__", run.folder.name), ("__COMPANY__", _js(run.row["company"])), ("__TITLE__", _js(run.row["title"])), ("__JOBID__", run.row["job_id"])):
        rev = rev.replace(k, v)
    rv = run.page(text=rev, name="review") or {}
    res, probs = _final_check(ws, run)
    if isinstance(rv, dict) and rv.get("empty_required"):
        probs.append("empty required fields: " + "; ".join(rv["empty_required"])[:300])
    if probs:
        return run.done("final_check_failed", problems=[p[:300] for p in probs][:12])
    table = [f"{x['field'][:60]} = {str(x['value'])[:50]}" for x in (res.get("summary_table") or [])][:40]
    if not submit:
        run.page(screenshot=run.folder / "review_before_submit.png", name="shot")
        return run.done("ready", files=rv.get("files") if isinstance(rv, dict) else None, summary=table, skipped=r.get("skipped"),
                        detail="final check passed; stopped before Submit (--no-submit)")
    done = _already_confirmed(ws, run)
    if done:
        return done
    sb = run.page(RUNNER / "ash_submit.js") or {}
    if sb.get("submitted"):
        _mark_applied(ws, run)
        return run.done("applied", fields_checked=len(table), skipped=r.get("skipped"))
    if sb.get("captcha") or sb.get("spam_flag"):
        return run.done("blocked", detail="Ashby stopped the submission (captcha / spam check): she submits this one from her own browser. " + str(sb.get("text"))[:200])
    return run.done("needs_claude", detail="submit not confirmed: " + json.dumps(sb)[:400])


# ---------------------------------------------------------------- entry point
def apply(ws, target, submit=None):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    rows = ws.load_tracker()
    key = str(target).replace("\\", "/").rstrip("/").split("/")[-1]
    row = next((r for r in rows if r["job_id"] == target), None) or \
        next((r for r in rows if r.get("folder") and r["folder"].replace("\\", "/").rstrip("/").split("/")[-1] == key), None)
    if not row:
        return {"status": "error", "detail": f"not in tracker: {target}"}
    base = {"job_id": row["job_id"], "company": row["company"]}
    if row["status"] in ("applied", "rejected", "closed"):
        return {"status": "error", **base, "detail": f"tracker status is already '{row['status']}' - never apply twice"}
    prof = ws.profile() or {}
    excl = [str(x).lower() for x in ((prof.get("job_preferences") or {}).get("excluded_companies") or prof.get("excluded_companies") or [])]
    if any(x and x in row["company"].lower() for x in excl):
        return {"status": "error", **base, "detail": "company is on the excluded list"}
    cap = int((ws.cfg("search", {}) or {}).get("max_per_company_per_day") or 2)
    same = [r for r in rows if r["company"] == row["company"] and r["status"] == "applied" and r.get("date_applied") == today()]
    if len(same) >= cap:
        return {"status": "error", **base, "detail": f"already {len(same)} applications to this company today (max {cap})"}
    folder = ws.root / (row.get("folder") or "").replace("\\", "/")
    if not row.get("folder") or not (folder / "tailored.json").exists():
        return {"status": "error", **base, "detail": "no tailored application folder - tailor first"}
    why_not = _posting_blocker(ws, row, folder)
    if why_not:  # "can't sponsor or accept H-1B" / "permanent work authorization required": not eligible, skip it
        ws.set_fields(row["job_id"], status="skipped", notes="; ".join(x for x in (row.get("notes", ""), f"apply: {why_not}") if x)[:400])
        return {"status": "not_eligible", **base, "detail": why_not}
    run = Run(ws, row, folder)
    _CTX.clear()  # one process can apply to several jobs (apply-queue): nothing carries over
    answers.CONTEXT["company"] = row["company"]  # company-scoped answer-bank entries
    _CTX.update(company=row["company"], job_id=row["job_id"],
                salary_floor=answers.posted_salary_min(load_json(folder / "job.json", {}) or {}) or answers.posted_salary_min(row))
    run.resume = next(iter(sorted(folder.glob("Resume_*.pdf"))), None)
    run.cover = next(iter(sorted(folder.glob("CoverLetter_*.pdf"))), None)
    if not run.resume:
        return run.done("error", detail="no Resume_*.pdf in the folder - run build first")
    if submit is None:
        submit = (prof.get("submit_policy") or {}).get("mode") == "auto_after_final_check"
    ats, url, why = resolve_ats(row)
    if ats not in RUNNERS:
        return run.done("needs_claude", detail=f"{why}: use the browser tools", ats=ats)
    if url and url not in (row.get("apply_url"), row.get("url")):
        run.row = {**row, "apply_url": url}  # in memory only (the real posting behind a company-site / LinkedIn link)
    missing = [f for f in (("wd_auth.js", "wd_myinfo.js", "wd_auto.js", "wd_review.js") if ats == "workday" else () if ats == "ashby" else ("gh_fill.js", "gh_review.js"))
               if not (_scripts(ws) / f).exists()]
    if missing:
        return run.done("error", detail="page scripts missing in .playwright-mcp: " + ", ".join(missing))
    if not ensure_browser(ws):
        return run.done("error", detail="could not start Chrome with remote debugging (set JH_CHROME to chrome.exe)")
    _serve(ANSWER_PORT, _json_handler(post=_answer_post(ws)))
    try:
        return {"workday": workday, "ashby": ashby}.get(ats, greenhouse)(ws, run, submit)
    except Exception as e:
        return run.done("error", detail=f"{type(e).__name__}: {str(e)[:400]}")
