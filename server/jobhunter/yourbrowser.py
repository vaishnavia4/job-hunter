"""`python -m jobhunter --workspace WS your-browser` -> WS/YOUR_BROWSER.md

Every tracker job with status=blocked whose blocker needs the candidate's OWN browser (CAPTCHA, Cloudflare / bot check,
social sign-in, LinkedIn-only posting), grouped by blocker type: apply URL, resume + cover-letter PDF paths, salary, and
the key answers from the answer bank. Blocker text comes from BLOCKERS.md (Open section), data/new_blockers_*.md and
the tracker notes. Other blockers (questions, password resets, ...) are only counted. Never writes a password.
"""
import re
from datetime import date

from . import answers
from .workspace import Workspace, load_json

TYPES = [  # (key, heading, regex) - first match wins
    ("cloudflare", "Cloudflare / bot check", re.compile(
        r"cloudflare|turnstile|verify(ing)? (that )?you are (a )?human|checking (if the site connection is secure|your browser)"
        r"|bot (check|protection|detection)|perimeterx|press (and|&) hold|human verification", re.I)),
    ("captcha", "CAPTCHA", re.compile(r"captcha|i'?m not a robot|are you a robot", re.I)),
    ("social_signin", "Social sign-in (Google / LinkedIn / Apple / Microsoft)", re.compile(
        r"sign[- ]?(in|up) with (google|apple|linkedin|microsoft|facebook)|(google|linkedin|apple|microsoft) (sign[- ]?in|log[- ]?in|account|sso|oauth)"
        r"|social (sign|log)[- ]?in|\bsso\b|single sign[- ]on", re.I)),
    ("linkedin_only", "LinkedIn-only posting", re.compile(
        r"linkedin[- ]only|only (on|via|through) linkedin|(linkedin )?easy apply|apply (on|via|through) linkedin"
        r"|no (company|ats|external) (site|link|posting|application)", re.I)),
]
KEY_QUESTIONS = [
    ("Legally authorized to work in the US", "Are you legally authorized to work in the United States?"),
    ("Sponsorship now or in the future", "Will you now or in the future require visa sponsorship?"),
    ("Start date", "When can you start?"),
    ("Notice period", "What is your notice period?"),
    ("Current location", "Current location"),
    ("Willing to relocate", "Are you willing to relocate?"),
    ("How did you hear about us", "How did you hear about this job?"),
    ("Gender", "Gender"),
    ("Hispanic or Latino", "Are you Hispanic or Latino?"),
    ("Race", "Race"),
    ("Veteran status", "Veteran status"),
    ("Disability", "Disability status"),
    ("Pronouns", "Pronouns"),
]


def _sections(text, open_only=False):
    """Markdown -> [(heading, body)] split on ##/### headings. open_only: only the '## Open' part (BLOCKERS.md)."""
    if open_only:
        m = re.search(r"^##\s+Open\b.*?$(.*?)(^##\s+(Resolved|Done)\b|\Z)", text, re.M | re.S | re.I)
        text = m.group(1) if m else text
    out, head, body = [], "", []
    for line in text.splitlines():
        if re.match(r"#{2,3}\s", line):
            if head or body:
                out.append((head, "\n".join(body)))
            head, body = line.lstrip("#").strip(), []
        elif not re.match(r"\s*-\s*\**RESOLVED", line, re.I):
            body.append(line)
    if head or body:
        out.append((head, "\n".join(body)))
    return out


def _co_words(company):
    w = [x for x in re.findall(r"[a-z0-9]+", (company or "").lower())
         if x not in ("inc", "llc", "corp", "corporation", "co", "company", "the", "group", "usa", "us", "ltd", "plc", "holdings")]
    return w[:2]


def blocker_text(sections, row):
    """All blocker notes about this job: sections/bullets naming its job_id, or headed by its company name."""
    jid, words = row["job_id"], _co_words(row.get("company"))
    found = []
    for head, body in sections:
        if jid and (jid in head or jid in body):
            # a section listing several jobs: keep only the bullet(s) about this job, plus the section's lead line
            bullets = [b for b in re.split(r"\n(?=\s*-\s)", body) if jid in b]
            found.append(head + "\n" + "\n".join(bullets or [body]))
        elif words and re.search(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b", head.lower()):
            found.append(head + "\n" + body)
    return "\n".join(found)


def classify(text):
    for key, title, rx in TYPES:
        m = rx.search(text or "")
        if m:
            s = max(0, m.start() - 120)
            if s:  # start at a word boundary
                s = next((i + 1 for i in range(s, m.start()) if text[i].isspace()), s)
            excerpt = re.sub(r"\s+", " ", text[s:m.end() + 140]).strip()
            return key, excerpt
    return None, ""


def _pdfs(ws, row):
    if not row.get("folder"):
        return None, None, None
    folder = ws.root / row["folder"].replace("\\", "/")
    res = next(iter(sorted(folder.glob("Resume_*.pdf"))), None)
    cov = next(iter(sorted(folder.glob("CoverLetter_*.pdf"))), None)
    return folder, res, cov


def build(ws):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    secs = []
    if (ws.root / "BLOCKERS.md").exists():
        secs += _sections((ws.root / "BLOCKERS.md").read_text(encoding="utf-8", errors="replace"), open_only=True)
    for f in sorted(ws.data.glob("new_blockers_*.md")):
        secs += _sections(f.read_text(encoding="utf-8", errors="replace"))
    prof = ws.profile() or {}
    groups, other = {k: [] for k, _, _ in TYPES}, []
    for row in ws.load_tracker():
        if row.get("status") != "blocked":
            continue
        text = (row.get("notes") or "") + "\n" + blocker_text(secs, row)
        kind, excerpt = classify(text)
        if not kind:
            other.append(row)
            continue
        folder, res, cov = _pdfs(ws, row)
        job = load_json(folder / "job.json", {}) if folder else {}
        floor = answers.posted_salary_min(job or {}) or answers.posted_salary_min(row)
        sal = answers.apply_salary_floor(answers.lookup(ws, "What are your salary expectations?"), floor)
        groups[kind].append({"row": row, "excerpt": excerpt, "folder": folder, "resume": res, "cover": cov,
                             "posted": (job or {}).get("salary") or (job or {}).get("salary_text") or row.get("salary") or "",
                             "ask": sal.get("answer") if sal.get("status") == "ok" else ""})
    return groups, other, prof


def _key_answers(ws, prof):
    out = []
    pers = prof.get("personal", {}) or {}
    for lab, key in (("Name", "full_name"), ("Email", "email"), ("Phone", "phone"), ("LinkedIn", "linkedin"),
                     ("GitHub", "github"), ("Website", "website")):
        if pers.get(key):
            out.append((lab, str(pers[key])))
    exp = prof.get("experience", {}) or {}
    if exp.get("current_employer"):
        out.append(("Current employer / title", f"{exp.get('current_employer')} - {exp.get('current_title', '')}".strip(" -")))
    for lab, q in KEY_QUESTIONS:
        r = answers.lookup(ws, q)
        if r.get("status") == "ok" and r.get("answer"):
            out.append((lab, str(r["answer"])))
    return out


def write(ws):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    groups, other, prof = build(ws)
    n = sum(len(v) for v in groups.values())
    L = [f"# Apply from your own browser - {date.today().isoformat()}", "",
         f"{n} blocked application(s) need your own browser (the apply window cannot pass these checks). "
         "Open the link in your normal Chrome, upload the files listed, use the answers below, then tell Claude "
         "\"applied: <company>\".", ""]
    L += ["## Your answers (same for every job)", ""] + [f"- **{lab}:** {val}" for lab, val in _key_answers(ws, prof)]
    L += ["- **Salary:** listed per job below (never below the posting's own minimum)", ""]
    for key, title, _ in TYPES:
        items = groups[key]
        if not items:
            continue
        L += [f"## {title} ({len(items)})", ""]
        for it in sorted(items, key=lambda x: x["row"]["company"].lower()):
            r = it["row"]
            L += [f"### {r['company']} - {r['title']}", "",
                  f"- **Apply:** {r.get('apply_url') or r.get('url') or '(no link saved)'}",
                  f"- **Resume:** {it['resume'] or '(no Resume_*.pdf - run build)'}",
                  f"- **Cover letter:** {it['cover'] or '(none)'}",
                  f"- **Salary:** answer {it['ask'] or '-'}" + (f" (posting: {it['posted']})" if it["posted"] else ""),
                  f"- **Blocker:** {it['excerpt'][:300]}",
                  f"- job_id `{r['job_id']}`" + (f" - folder `{it['folder']}`" if it["folder"] else ""), ""]
    if other:
        L += ["## Other blocked jobs (not a browser problem - see BLOCKERS.md)", ""]
        L += [f"- {r['company']} - {r['title'][:70]} (`{r['job_id']}`)" for r in other] + [""]
    out = ws.root / "YOUR_BROWSER.md"
    out.write_text("\n".join(L), encoding="utf-8")
    return {"path": str(out), "jobs": n, "by_type": {k: len(v) for k, v in groups.items() if v}, "other_blocked": len(other)}
