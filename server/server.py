"""job-hunter MCP server (stdio).  Tools operate on a WORKSPACE folder:
explicit `workspace` arg > $JOB_HUNTER_WORKSPACE > $CLAUDE_PROJECT_DIR > cwd.
"""
import contextlib
import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # mcp SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server  # noqa: E402
except ImportError:  # mcp SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # noqa: E402

from jobhunter import alerts, answers, applications, extract, intake, portfolio, resume, search, skills_gap  # noqa: E402
from jobhunter.workspace import Workspace, init_workspace as _init  # noqa: E402

mcp = _Server("jobs")


def _ws(workspace):
    return Workspace(workspace or None)


def _j(obj):
    return json.dumps(obj, indent=2, default=str)


@contextlib.contextmanager
def _quiet():
    """Never let library prints corrupt the stdio protocol."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        yield buf


@mcp.tool()
def init_workspace(workspace: str = "") -> str:
    """Create the job-hunter workspace layout (profile/, config/, data/, jobs/, applications/, CLAUDE.md) from templates.
    Never overwrites existing files. Run once per person, in the folder they use for their job search."""
    with _quiet():
        ws, created = _init(workspace or None)
    return _j({"workspace": str(ws.root), "created": created,
               "next": "Fill profile/profile.json, profile/master_resume.json and config/*.json (see the job-setup skill)."})


@mcp.tool()
def extract_resume_text(path: str) -> str:
    """Return the plain text of a resume file (.docx, .pdf, .txt, .md) so it can be parsed into master_resume.json."""
    return extract.extract_text(path)


@mcp.tool()
def search_jobs(workspace: str = "", limit: int = 0, analyze_only: bool = False, dry_run: bool = False,
                exclude_ats: list[str] | None = None, preferred_location: bool = False) -> str:
    """Search all configured job boards, score jobs against the workspace config, add the top new ones to the tracker
    (status=new) and refresh the skills-gap report. analyze_only refreshes market data without adding jobs;
    dry_run touches nothing. Takes 1-3 minutes."""
    with _quiet():
        res = search.search(_ws(workspace), limit=limit or None, analyze_only=analyze_only, dry_run=dry_run,
                            exclude_ats=exclude_ats or (), preferred_location=preferred_location)
    return _j(res)


@mcp.tool()
def read_job_alerts(workspace: str = "", days: int = 0, dry_run: bool = False) -> str:
    """Read LinkedIn/Jobright job-alert emails from Gmail (IMAP, App Password from profile/credentials.json "gmail"),
    parse each LinkedIn job from its public guest page, score it like search_jobs and add matches to the tracker
    (status=new). days = look-back window (default: since last run, first run 3 days); dry_run touches nothing."""
    with _quiet():
        return _j(alerts.read_alerts(_ws(workspace), days=days or None, dry_run=dry_run, log=lambda m: None))


@mcp.tool()
def add_job(workspace: str = "", url: str = "", title: str = "", company: str = "", location: str = "",
            description: str = "") -> str:
    """Manual intake: add a job from a pasted link. Fetches the posting when title/company/description are missing,
    saves jobs/jd/<id>.json and a tracker row (status new, scored when possible). LinkedIn/Indeed links are
    discovery only: find the posting on the company's own site to apply."""
    with _quiet():
        return _j(intake.add_job(_ws(workspace), url, title, company, location, description))


@mcp.tool()
def build_portfolio(workspace: str = "", out_dir: str = "portfolio", resume_pdf: bool = True) -> str:
    """Build public portfolio files from master_resume.json into out_dir: static site (index.html, style.css, site.js,
    data.json, Pages workflow), PUBLIC resume.pdf (no phone, street address or visa status), PROFILE_README.md.
    No em/en dashes in generated text. Review for internal numbers and coworker names before publishing."""
    with _quiet():
        return _j(portfolio.build_portfolio(_ws(workspace), out_dir, resume_pdf=resume_pdf))


@mcp.tool()
def archive_skipped(workspace: str = "") -> str:
    """Move application folders of skipped jobs to applications/_skipped and update the tracker."""
    with _quiet():
        return _j({"moved": intake.archive_skipped(_ws(workspace))})


@mcp.tool()
def validate_boards(workspace: str = "") -> str:
    """Check which job boards in config/companies.json respond (use after editing the company list)."""
    with _quiet():
        return _j(search.validate_boards(_ws(workspace)))


@mcp.tool()
def list_jobs(workspace: str = "", status: str = "") -> str:
    """List tracked jobs (optionally filtered by status: new, tailored, ready, applied, interview, offer, rejected, skipped, blocked)."""
    rows = _ws(workspace).load_tracker()
    keep = ["job_id", "status", "score", "company", "title", "location", "ats", "apply_url", "salary", "folder", "notes"]
    return _j([{k: r.get(k, "") for k in keep} for r in rows if not status or r["status"] == status])


@mcp.tool()
def prepare_application(workspace: str = "", job_id: str = "", next_n: int = 0, level: str = "") -> str:
    """Create applications/<Company>_<Role>/ with job.json, JD.md and notes.md for a tracked job
    (or for the next `next_n` highest-scoring 'new' jobs). `level` = low | medium | high tailoring depth
    (default: profile tailoring.default_level, else medium). Returns each folder, its level and what that level allows."""
    ws = _ws(workspace)
    with _quiet():
        folders = applications.prepare_next(ws, next_n) if next_n else [applications.prepare(ws, job_id)]
        out = []
        for f in folders:
            lvl = resume.tailor_level(ws, f, level or None)
            resume.set_tailor_level(f, lvl)
            out.append({"folder": str(f), "tailor_level": lvl, "level_rules": resume.LEVEL_GUIDE[lvl]})
    return _j(out)


@mcp.tool()
def build_resume(workspace: str = "", folder: str = "", level: str = "") -> str:
    """Render tailored.json (+ cover_letter.md) in an application folder to DOCX/PDF, run the truth check
    (no skill/cert/employer/date not in master_resume.json; single-title headline), check page count (<=2)
    and write match_report.md + changes.md (every bullet: kept / reworded vs the master, checked against the
    low/medium/high tailoring budget). Every number must exist in the master. Fix every issue it reports, then rebuild."""
    with _quiet():
        return _j(resume.build(_ws(workspace), folder, level or None))


@mcp.tool()
def update_status(workspace: str = "", job_id: str = "", fields: dict | None = None) -> str:
    """Update tracker fields for a job, e.g. {"status": "applied", "submitted_by": "user", "notes": "..."}.
    status=applied stamps date_applied automatically."""
    with _quiet():
        return _j(_ws(workspace).set_fields(job_id, **(fields or {})))


@mcp.tool()
def sync_decisions(workspace: str = "") -> str:
    """Copy screening decisions (applications/*/decision.json: apply -> tailored, skip -> skipped) into the tracker."""
    with _quiet():
        return _j({"synced": applications.sync_decisions(_ws(workspace))})


@mcp.tool()
def skills_gap_report(workspace: str = "") -> str:
    """Rebuild skills_gap.md (market demand vs. the user's skills, with learning paths) and return the top gaps."""
    with _quiet():
        return _j(skills_gap.run(_ws(workspace)))


@mcp.tool()
def stats(workspace: str = "") -> str:
    """Tracker status counts plus the workspace path and approval progress."""
    ws = _ws(workspace)
    pol = (ws.profile() or {}).get("submit_policy", {})
    return _j({"workspace": str(ws.root), "initialized": ws.is_initialized(), "counts": ws.stats(),
               "approvals": f"{pol.get('approved_so_far', 0)}/{pol.get('approve_first_n', 20)}"})


@mcp.tool()
def lookup_answer(workspace: str = "", question_text: str = "", options: list[str] | None = None, company: str = "") -> str:
    """Answer an application-form question from the user's answer bank. Call this for EVERY question before filling it.
    Pass the exact label text and, for dropdowns/radios, the list of visible option texts.
    status: ok (fill `option` if given, else `answer`) | ASK_USER (unknown: ask, then record_answer) |
    AMBIGUOUS_OPTIONS (several options fit: ask) | USER_MUST_TICK (legal attestation: user ticks it) |
    GENERATE_ESSAY (write a truthful job-specific answer). Learned user corrections always win.
    company = the employer of the form, so answers saved for one employer only are used only there."""
    answers.CONTEXT["company"] = company or ""
    return _j(answers.lookup(_ws(workspace), question_text, options or None))


@mcp.tool()
def record_answer(workspace: str = "", question_text: str = "", answer: str = "", source: str = "user_correction",
                  note: str = "", options_hint: list[str] | None = None, company: str = "") -> str:
    """Save an answer so the question is never asked (or gotten wrong) again. source: user_correction (the user changed
    or told you the answer), user_filled (the user filled it on the page themselves), setup (interview default).
    options_hint = regexes, most specific first, used to pick the right dropdown option (e.g. ["south asian","indian"]).
    company = set it when the answer is right for this employer only (an office, a team, a site): never used elsewhere."""
    return _j(answers.record(_ws(workspace), question_text, answer, source, note, options_hint, company=company or None))


@mcp.tool()
def verify_form(workspace: str = "", fields: list[dict] | None = None) -> str:
    """Before saying 'ready to submit': read back EVERY field on the page as {label, value, options?, required?, kind?}
    (kind='file' for uploads, value = file name) and check them against the answer bank. Returns mismatches,
    missing_required, unknown (filled but not in the bank - confirm + record), user_must_tick, file_problems
    (e.g. resume in the Cover Letter box) and pass=true/false. Fix and re-verify until pass."""
    return _j(answers.verify_form(_ws(workspace), fields or []))


@mcp.tool()
def final_review(workspace: str = "", review: dict | None = None) -> str:
    """MANDATORY last step before 'ready to submit' / clicking Submit. On the Review page (or the filled single-page
    form) read back ALL values and the page text, then pass review = {company, title, fields:[{label,value,required,
    options?,kind?}], files:[uploaded file names], page_text: full review-page text}. Re-runs verify_form, checks every
    required field, that the resume file carries the company name and the cover-letter slot holds a CoverLetter file,
    and scans the text for red flags (wrong degree/veteran/race/gender, future end date on the current job, wrong
    salary, errors). Returns {ok, problems, summary_table}. Fix every problem and re-run until ok=true."""
    return _j(answers.final_review(_ws(workspace), review or {}))



@mcp.tool()
def read_application_responses(workspace: str = "", days: int = 14, dry_run: bool = True) -> str:
    """Read employer replies in Gmail (IMAP, headers first, bodies only for ATS / tracked-company senders), classify
    each as application_received / rejected / interview / offer / action_needed / other, and match it to a tracker row.
    With dry_run=false: moves status to rejected/interview/offer only for confident, unambiguous matches and only
    forward, appends 'email <date>: <class> - <subject>' notes, and records data/responses.json (Message-ID dedupe).
    Returns counts, status changes and a digest (subjects only, never email bodies)."""
    from jobhunter import responses
    with _quiet():
        res = responses.read_responses(_ws(workspace), days=days or 14, dry_run=dry_run, log=lambda m: None)
    res["results"] = [{k: r[k] for k in ("date", "class", "confident", "companies", "subject", "status_change")}
                      for r in res["results"]]
    return _j(res)


@mcp.tool()
def weekly_report(workspace: str = "", days: int = 7, out_dir: str = "reports") -> str:
    """Weekly report from the tracker + data/responses.json: applications this period/total, funnel
    (found -> tailored -> applied -> responded -> interview -> offer), response/interview rates by ATS/source,
    company type (H-1B flags), tailoring level and location, top skip reasons, jobs waiting on the user, and 3
    data-driven suggestions. Writes reports/<date>-weekly.md and a 'Weekly' sheet in tracker.xlsx."""
    from jobhunter import report
    with _quiet():
        res = report.weekly_report(_ws(workspace), days=days or 7, out_dir=out_dir or "reports")
    return _j(res)


@mcp.tool()
def interview_prep(workspace: str = "", target: str = "") -> str:
    """Write applications/<folder>/interview_prep.md for an application folder name or tracker job_id: role snapshot,
    likely questions from the JD, a STAR story per requirement quoted from master_resume.json (metrics exact),
    reworded resume lines to defend (changes.md), honest gap framing, and 5 questions to ask them. No LLM calls."""
    from jobhunter import prep
    with _quiet():
        res = prep.interview_prep(_ws(workspace), target)
    return _j(res)

if __name__ == "__main__":
    mcp.run()
