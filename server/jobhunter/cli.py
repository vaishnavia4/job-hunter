"""Command line:  python -m jobhunter <command> [--workspace PATH] ...

  init                         create workspace layout from templates
  extract <resume-file>        print resume text
  search [--limit N] [--analyze-only] [--dry-run] [--exclude-ats a,b] [--preferred-location]
  alerts [--days N] [--dry-run]  read LinkedIn/Jobright alert emails (Gmail App Password)
  add-job --url URL [--title T --company C --location L --description-file F]
  portfolio [--out DIR] [--no-pdf]  build public portfolio data, site files, resume PDF, profile README
  prescreen [--dry-run]        free rule-based skip of 'new' tracker jobs (ITAR, clearance, no sponsorship, off-target titles)
  archive-skipped              move skipped application folders to applications/_skipped
  validate-boards              check which company boards respond
  list [status]                list tracked jobs
  prepare <job_id> | --next N [--level low|medium|high]  create application folder(s) and set the tailoring level
  build <folder>               render tailored resume/cover letter + checks
  set <job_id> key=value ...   update tracker fields (e.g. status=applied)
  sync                         copy decision.json files into the tracker
  skills-gap                   refresh skills_gap.md
  stats                        status counts
  answer "<label>" [--options a|b|c]       look up a form answer
  record "<label>" "<answer>" [--source S] [--hints r1|r2] [--note N]
  verify <fields.json>         verify read-back form fields
  tailor <job_id|folder> [--model sonnet] [--level L]   one-call screen + tailor + build (prints measured cost)
  batch [--limit 10] [--model sonnet] [--no-submit]   tailor + apply the best new Workday/Greenhouse jobs, one summary
  apply <job_id|folder> [--no-submit]   token-free: sign in, fill, final-check, submit, track (one JSON result)
  your-browser                          write YOUR_BROWSER.md: blocked jobs that need her own browser (CAPTCHA,
                                        Cloudflare, social sign-in, LinkedIn-only) with links, PDFs, salary, answers
  apply-queue [--status tailored] [--limit N] [--no-submit]   apply to every job with that status, one after another
                                        (Workday last and spaced, max per company per day, never twice); one JSON summary
  final-check <review.json>    last pre-submit re-verification (fields, files, page text red flags)
  selfcheck                    compile every package module (syntax guard)
  responses [--days N] [--dry-run]  read employer replies in Gmail, classify, update tracker
  daily [--days 21] [--no-mail] [--open]  morning check: read replies, analyse rejections, rewrite the one tracker page (tracker.html)
  report [--days 7] [--out reports]  weekly funnel/response report (+ Weekly sheet in tracker.xlsx)
  prep <folder|job_id>         write interview_prep.md for an application
"""
import argparse
import json
import sys

from . import alerts, answers, applications, extract, intake, portfolio, resume, search, skills_gap
from .workspace import Workspace, init_workspace


def _out(text):
    """Print text that may hold non-cp1252 characters (Windows console) without crashing."""
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(str(text).encode(enc, "replace").decode(enc, "replace"))


def _p(obj):
    print(obj if isinstance(obj, str) else json.dumps(obj, indent=2, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="jobhunter")
    ap.add_argument("--workspace", "-w")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    e = sub.add_parser("extract"); e.add_argument("path")
    s = sub.add_parser("search"); s.add_argument("--limit", type=int); s.add_argument("--analyze-only", action="store_true"); s.add_argument("--dry-run", action="store_true"); s.add_argument("--exclude-ats", default=""); s.add_argument("--preferred-location", action="store_true"); s.add_argument("--ats", default="", help="only these boards, e.g. workday"); s.add_argument("--slow", action="store_true", help="one Workday call every 60-90 s (overnight)")
    al = sub.add_parser("alerts"); al.add_argument("--days", type=int); al.add_argument("--dry-run", action="store_true")
    aj = sub.add_parser("add-job"); aj.add_argument("--url", required=True); aj.add_argument("--title", default=""); aj.add_argument("--company", default=""); aj.add_argument("--location", default=""); aj.add_argument("--description-file")
    ps = sub.add_parser("prescreen"); ps.add_argument("--dry-run", action="store_true")
    sub.add_parser("archive-skipped")
    pf = sub.add_parser("portfolio"); pf.add_argument("--out", default="portfolio"); pf.add_argument("--no-pdf", action="store_true")
    sub.add_parser("validate-boards")
    l = sub.add_parser("list"); l.add_argument("status", nargs="?")
    pr = sub.add_parser("prepare"); pr.add_argument("job_id", nargs="?"); pr.add_argument("--next", type=int); pr.add_argument("--level", choices=["auto", "low", "medium", "high"])
    b = sub.add_parser("build"); b.add_argument("folder"); b.add_argument("--level", choices=["auto", "low", "medium", "high"])
    st = sub.add_parser("set"); st.add_argument("job_id"); st.add_argument("fields", nargs="*")
    sub.add_parser("sync"); sub.add_parser("skills-gap"); sub.add_parser("stats")
    an = sub.add_parser("answer"); an.add_argument("label"); an.add_argument("--options"); an.add_argument("--company", default="", help="employer of the form (company-scoped answers)")
    rc = sub.add_parser("record"); rc.add_argument("label"); rc.add_argument("answer"); rc.add_argument("--source", default="user_correction"); rc.add_argument("--hints"); rc.add_argument("--note", default=""); rc.add_argument("--company", default=None, help="this answer is for this employer only")
    vf = sub.add_parser("verify"); vf.add_argument("fields_json")
    fc = sub.add_parser("final-check"); fc.add_argument("review_json")
    sub.add_parser("selfcheck")
    cl = sub.add_parser("cleanup"); cl.add_argument("--dry-run", action="store_true")
    sub.add_parser("export")
    mv = sub.add_parser("mail-verify"); mv.add_argument("--host", default=""); mv.add_argument("--sender", default=""); mv.add_argument("--minutes", type=int, default=15); mv.add_argument("--wait", type=int, default=0); mv.add_argument("--save", default="", help="write the link/code to this file and print only a redacted summary (links are secrets)")
    hi = sub.add_parser("h1b-import"); hi.add_argument("--years", default="2022,2023")
    hl = sub.add_parser("h1b"); hl.add_argument("company")
    rs = sub.add_parser("responses"); rs.add_argument("--days", type=int, default=14); rs.add_argument("--dry-run", action="store_true")
    dl = sub.add_parser("daily"); dl.add_argument("--days", type=int, default=21); dl.add_argument("--no-mail", action="store_true"); dl.add_argument("--open", action="store_true")
    wr = sub.add_parser("report"); wr.add_argument("--days", type=int, default=7); wr.add_argument("--out", default="reports")
    ip = sub.add_parser("prep"); ip.add_argument("target", help="application folder or tracker job_id")
    tl = sub.add_parser("tailor"); tl.add_argument("target", help="tracker job_id or application folder"); tl.add_argument("--model", default="sonnet"); tl.add_argument("--level", choices=["auto", "low", "medium", "high"]); tl.add_argument("--force", action="store_true")
    bt = sub.add_parser("batch"); bt.add_argument("--limit", type=int, default=10); bt.add_argument("--model", default="sonnet"); bt.add_argument("--no-submit", action="store_true"); bt.add_argument("--any-location", action="store_true")
    sub.add_parser("your-browser")
    aq = sub.add_parser("apply-queue"); aq.add_argument("--status", default="tailored"); aq.add_argument("--limit", type=int); aq.add_argument("--no-submit", action="store_true", help="stop each job on the Review page after the final check")
    apl = sub.add_parser("apply"); apl.add_argument("target", help="tracker job_id or application folder"); apl.add_argument("--no-submit", action="store_true", help="stop on the Review page after the final check")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        ws, created = init_workspace(a.workspace)
        _p({"workspace": str(ws.root), "created": created})
        return
    if a.cmd == "selfcheck":
        from pathlib import Path
        bad = []
        files = sorted(Path(__file__).resolve().parent.rglob("*.py"))
        for f in files:
            try:
                compile(f.read_text(encoding="utf-8"), str(f), "exec")
            except (SyntaxError, ValueError) as e:
                bad.append(f"{f}: {e}")
        _p({"checked": len(files), "ok": not bad, "errors": bad})
        sys.exit(1 if bad else 0)
    ws = Workspace(a.workspace)
    if a.cmd == "extract":
        print(extract.extract_text(a.path))
    elif a.cmd == "search":
        res = search.search(ws, limit=a.limit, analyze_only=a.analyze_only, dry_run=a.dry_run, log=lambda m: print(m, file=sys.stderr),
                            exclude_ats=[x.strip() for x in a.exclude_ats.split(',') if x.strip()], preferred_location=a.preferred_location,
                            only_ats=[x.strip().lower() for x in a.ats.split(',') if x.strip()], slow=a.slow)
        if not (a.dry_run or a.analyze_only):
            # free re-check of the new jobs, incl. application-form questions ("no visa sponsorship/transfer")
            ps = search.prescreen(ws)
            if isinstance(res, dict):
                res["prescreen"] = {k: ps[k] for k in ("skipped", "by_reason")}
        _p(res)
    elif a.cmd == "alerts":
        _p(alerts.read_alerts(ws, days=a.days, dry_run=a.dry_run, log=lambda m: print(m, file=sys.stderr)))
    elif a.cmd == "add-job":
        desc = open(a.description_file, encoding="utf-8").read() if a.description_file else ""
        _p(intake.add_job(ws, a.url, a.title, a.company, a.location, desc))
    elif a.cmd == "portfolio":
        _p(portfolio.build_portfolio(ws, a.out, resume_pdf=not a.no_pdf))
    elif a.cmd == "prescreen":
        _p(search.prescreen(ws, dry_run=a.dry_run))
    elif a.cmd == "archive-skipped":
        _p({"moved": intake.archive_skipped(ws)})
    elif a.cmd == "validate-boards":
        _p(search.validate_boards(ws))
    elif a.cmd == "list":
        for r in ws.load_tracker():
            if not a.status or r["status"] == a.status:
                print(f"{r['status']:9} [{r['score']:>3}] {r['company'][:22]:22} | {r['title'][:50]:50} | {r['job_id']}")
    elif a.cmd == "prepare":
        folders = applications.prepare_next(ws, a.next) if a.next else [applications.prepare(ws, a.job_id)]
        lvl_set = []
        for f in folders:
            lvl = resume.tailor_level(ws, f, a.level)
            resume.set_tailor_level(f, lvl)
            lvl_set.append(f"{f.name}: tailor level {lvl} - {resume.LEVEL_GUIDE[lvl]}")
        print("\n".join(lvl_set))
        for f in folders:
            print(f)
    elif a.cmd == "build":
        _p(resume.build(ws, a.folder, a.level))
    elif a.cmd == "set":
        _p(ws.set_fields(a.job_id, **dict(x.split("=", 1) for x in a.fields)))
    elif a.cmd == "sync":
        _p({"synced": applications.sync_decisions(ws)})
    elif a.cmd == "skills-gap":
        _p(skills_gap.run(ws))
    elif a.cmd == "stats":
        _p(ws.stats())
    elif a.cmd == "answer":
        answers.CONTEXT["company"] = a.company
        _p(answers.lookup(ws, a.label, a.options.split("|") if a.options else None))
    elif a.cmd == "record":
        _p(answers.record(ws, a.label, a.answer, a.source, a.note, a.hints.split("|") if a.hints else None, company=a.company))
    elif a.cmd == "verify":
        _p(answers.verify_form(ws, json.load(open(a.fields_json, encoding="utf-8"))))
    elif a.cmd == "cleanup":
        from . import cleanup
        _p(cleanup.run(ws, a.dry_run))
    elif a.cmd == "h1b-import":
        from . import h1b
        _p(h1b.import_data(ws, [int(y) for y in a.years.split(",")]))
    elif a.cmd == "h1b":
        from . import h1b
        _p(h1b.lookup(ws, a.company) or {"company": a.company, "h1b": "no record"})
    elif a.cmd == "mail-verify":
        from . import mail_verify
        r = mail_verify.find_verification(ws, a.minutes, a.host, a.sender, a.wait) or {"found": False}
        if a.save and r.get("value"):
            __import__("pathlib").Path(a.save).write_text(r["value"], encoding="utf-8")
            kind = "reset" if "passwordreset" in r["value"] else ("activation" if r.get("type") == "link" else r.get("type"))
            r = {**{k: v for k, v in r.items() if k != "value"}, "saved_to": a.save, "kind": kind}
        _p(r)
    elif a.cmd == "tailor":
        from . import tailor
        res = tailor.tailor(ws, a.target, model=a.model, level=a.level, force=a.force)
        _p(res)
        sys.exit(0 if res.get("status") in ("tailored", "skipped") else 2)
    elif a.cmd == "batch":
        from . import batch
        res = batch.run(ws, limit=a.limit, model=a.model, submit=False if a.no_submit else None, any_location=a.any_location, log=lambda m: print(m, file=sys.stderr, flush=True))
        _p({k: v for k, v in res.items() if k != "items"})
    elif a.cmd == "apply":
        from . import autoapply
        res = autoapply.apply(ws, a.target, submit=False if a.no_submit else None)
        _p(res)
        sys.exit(0 if res.get("status") in ("applied", "ready") else 2)
    elif a.cmd == "your-browser":
        from . import yourbrowser
        _p(yourbrowser.write(ws))
    elif a.cmd == "apply-queue":
        from . import applyqueue
        res = applyqueue.run(ws, status=a.status, limit=a.limit, submit=False if a.no_submit else None, log=lambda m: print(m, file=sys.stderr))
        _p(res)
    elif a.cmd == "export":
        _p({"xlsx": ws.export_xlsx()})
    elif a.cmd == "final-check":
        res = answers.final_review(ws, json.load(open(a.review_json, encoding="utf-8")))
        _p(res)
        sys.exit(0 if res["ok"] else 1)
    elif a.cmd == "responses":
        from . import responses
        res = responses.read_responses(ws, days=a.days, dry_run=a.dry_run, log=lambda m: print(m, file=sys.stderr))
        _out(res.pop("digest"))
        _p({k: v for k, v in res.items() if k != "results"} | {"results": [
            {k: r[k] for k in ("date", "class", "confident", "companies", "subject", "status_change")} for r in res["results"]]})
    elif a.cmd == "daily":
        from . import daily
        res = daily.daily(ws, days=a.days, read_mail=not a.no_mail, log=lambda m: print(m, file=sys.stderr))
        if a.open:
            import webbrowser
            from pathlib import Path
            webbrowser.open(Path(res["tracker_page"]).as_uri())
        print(json.dumps(res, indent=2, ensure_ascii=True))
    elif a.cmd == "report":
        from . import report
        res = report.weekly_report(ws, days=a.days, out_dir=a.out)
        _out(res.pop("markdown"))
        _p(res)
    elif a.cmd == "prep":
        from . import prep
        _p(prep.interview_prep(ws, a.target))


if __name__ == "__main__":
    main(sys.argv[1:])
