"""Regression tests for the Dec 2026 runner fixes (answer matching, salary, dates, skills, folders, mail, throttle).
Plain pytest style; every test builds its own fixture workspace (fictional applicant, no real data).
Run: python -m pytest tests/test_runner_fixes.py -q   (from server/)"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobhunter import answers  # noqa: E402
from jobhunter.workspace import Workspace, init_workspace, load_json, save_json  # noqa: E402


@pytest.fixture()
def ws(tmp_path):
    init_workspace(tmp_path)
    w = Workspace(tmp_path)
    p = w.profile()
    p["personal"].update(first_name="Jane", last_name="Doe", full_name="Jane Doe", city="Lakewood", state="Colorado",
                         state_code="CO", zip="80226", country="United States")
    p["work_authorization"].update(authorized_to_work_in_us="Yes", requires_sponsorship_now_or_future="Yes",
                                   us_citizen="No", unrestricted_authorization="No", authorized_for_any_employer="Yes",
                                   authorized_without_sponsorship="No", status_choice="Can work for any employer")
    p["eeo_voluntary"].update(veteran_status="I am not a protected veteran", transgender="Decline to self-identify")
    p.setdefault("job_preferences", {})["desired_salary_answer"] = "140000"
    p.setdefault("standard_answers", {})["over_18"] = "Yes"
    save_json(w.profile_dir / "profile.json", p)
    bank = load_json(w.profile_dir / "answer_bank.json", {"answers": []}) or {"answers": []}
    bank.setdefault("answers", [])
    bank["answers"] += [
        {"id": "current_location", "patterns": [], "source": "setup", "answer": "Lakewood, Colorado"},
        {"id": "veteran_status", "patterns": [], "source": "setup", "answer": "No military service",
         "options_hint": ["not a protected veteran", "\\bnot a veteran\\b", "i am not a veteran"]},
        # an old id-level answer and a newer correction for the same EEO topic
        {"id": "transgender", "patterns": [], "source": "user_correction", "answer": "No", "date": "2026-11-25"},
        {"id": "transgender", "patterns": ["(?=.*\\bidentify)(?=.*\\btransgender)"], "source": "user_correction",
         "answer": "I don't wish to answer", "date": "2026-12-26", "example": "Do you identify as transgender?"},
        # an over-broad learned pattern (one word) recorded for "Are you located in the US?"
        {"id": "custom_are_you_located_in_the_us", "patterns": ["(?=.*\\blocated)"], "source": "profile_fact",
         "answer": "Yes", "example": "Are you located in the US?"},
        {"id": "start_date", "patterns": ["(?=.*\\bearliest)(?=.*\\bavailable)(?=.*\\bstart)(?=.*\\bdate)"],
         "source": "profile_fact", "answer": "12/17/2026", "example": "What is your earliest available start date?"},
    ]
    save_json(w.profile_dir / "answer_bank.json", bank)
    return w


def L(ws, q, opts=None):
    return answers.lookup(ws, q, opts)


# 1. work-auth keywords need work-auth context
def test_unrestricted_employment_age_is_not_work_auth(ws):
    r = L(ws, "Do you meet the minimum age requirement for unrestricted employment in the country for which you are applying?", ["Yes", "No"])
    assert r["question_id"] != "auth_unrestricted"
    assert r["option"] == "Yes"


def test_terminated_by_any_employer_is_not_work_auth(ws):
    r = L(ws, "Have you ever been terminated by any employer?", ["Yes", "No"])
    assert r["question_id"] != "auth_any_employer"
    assert r.get("option") != "Yes" or r["status"] != "ok"


def test_real_unrestricted_question_still_matches(ws):
    r = L(ws, "Do you have unrestricted authorization to work in the United States?", ["Yes", "No"])
    assert (r["question_id"], r["option"]) == ("auth_unrestricted", "No")
    r = L(ws, "Are you legally authorized to work in the US for any employer?", ["Yes", "No"])
    assert r["option"] == "Yes"


# 2. work-auth multiple choice by meaning
INTERCOM = ["I am a US citizen, permanent resident, or otherwise authorized to work for any employer",
            "I am authorized to work but will require sponsorship now or in the future",
            "I am not authorized to work in the US"]


def test_work_auth_choice_picks_sponsorship(ws):
    r = L(ws, "Which of the following best describes your work authorization status?", INTERCOM)
    assert r["status"] == "ok" and r["option"] == INTERCOM[1]


def test_work_auth_choice_ranked(ws):
    opts = ["US Citizen or Permanent Resident", "I will require visa sponsorship in the future",
            "I currently require H-1B visa transfer/sponsorship", "I do not require sponsorship"]
    assert L(ws, "What is your work authorization?", opts)["option"] == opts[2]


def test_plain_status_list_keeps_bank_answer(ws):
    opts = ["Can work for any employer", "Can work for current employer", "Seeking work authorization"]
    assert L(ws, "U.S. Work Authorization Status", opts)["option"] == "Can work for any employer"


def test_final_check_accepts_sponsorship_statement(ws):
    v = answers.verify_form(ws, [{"label": "Which of the following best describes your work authorization status?",
                                  "value": INTERCOM[1], "required": True}])
    assert not v["mismatches"], v


# 3. veteran
def test_veteran_never_picks_veteran_just_not_protected(ws):
    opts = ["I am a protected veteran", "Veteran, just not protected", "I am not a veteran", "I don't wish to answer"]
    assert L(ws, "Veteran Status", opts)["option"] == "I am not a veteran"
    opts = ["I identify as one or more protected veteran classifications", "I am a veteran, but not a protected veteran",
            "Not a protected veteran", "Decline"]
    assert L(ws, "Protected veteran status", opts)["option"] == "Not a protected veteran"
    assert not answers._conflicts("I am not a veteran", -1, True)
    assert answers._conflicts("Veteran, just not protected", -1, True)


def test_page_flag_veteran_just_not_protected(ws):
    res = answers.final_review(ws, {"company": "Acme", "fields": [], "files": [], "page_text": "Veteran Status\nVeteran, just not protected"})
    assert any("just not protected" in p for p in res["problems"])


# 4. newest EEO answer wins over an old id-level default
def test_transgender_newest_answer(ws):
    for q in ("Are you transgender?", "Do you identify as transgender?"):
        r = L(ws, q, ["Yes", "No", "I don't wish to answer"])
        assert r["option"] == "I don't wish to answer", (q, r)


# 5. location fields never get Yes/No
@pytest.mark.parametrize("label", ["Location", "Location (City)", "Where are you located?", "Current location"])
def test_location_field_gets_place(ws, label):
    r = L(ws, label, None)
    assert r["status"] == "ok" and r["answer"].lower().startswith("lakewood"), r


# 10. Yes/No location questions from the profile city/state
@pytest.mark.parametrize("q,want", [
    ("Are you located in the New York City area?", "No"),
    ("Are you currently located in the NYC area?", "No"),
    ("Do you live in Colorado?", "Yes"),
    ("Are you based in Lakewood?", "Yes"),
    ("Do you currently reside in California?", "No"),
    ("Are you located in the US?", "Yes"),
])
def test_location_questions(ws, q, want):
    r = L(ws, q, ["Yes", "No"])
    assert r["option"] == want, r


def test_location_question_offices_not_decided(ws):
    assert answers.location_question_answer(ws.profile(), "Are you located near one of our US offices?") is None
    assert answers.location_question_answer(ws.profile(), "Are you willing to relocate to New York?") is None


def test_auto_pattern_not_one_word():
    p = answers.auto_pattern("Are you located in the US?")
    assert answers._match_any([p], answers.norm("Are you located in the US?"))
    assert not answers._match_any([p], answers.norm("Are you located in the NYC area?"))


# 8. stale stored start dates
def test_stale_start_date_moves_forward(ws):
    r = L(ws, "What is your earliest available start date?")
    want = (date.today() + timedelta(days=14)).strftime("%m/%d/%Y")
    assert r["answer"] == want
    assert answers._fresh_date((date.today() + timedelta(days=60)).strftime("%m/%d/%Y")) is None
    assert answers.start_date(14, "%Y-%m-%d", date(2026, 12, 26)) == "2027-01-09"


# 6. salary floor from the posting
def test_posted_salary_min():
    assert answers.posted_salary_min({"salary": "$155,000-$185,000"}) == 155000
    assert answers.posted_salary_min({"salary": "", "salary_text": "$150k - $190k"}) == 150000
    assert answers.posted_salary_min({"salary_text": "$60 - $80 per hour"}) is None
    assert answers.posted_salary_min({}) is None


def test_salary_floor_raises_answer_and_bracket(ws):
    r = L(ws, "What are your salary expectations?")
    assert answers.apply_salary_floor(r, 155000)["answer"] == "155000"
    assert answers.apply_salary_floor(r, 120000)["answer"] == "140000"   # never lower than the stored answer
    opts = ["$100,000 - $125,000", "$125,000 - $150,000", "$150,000 - $175,000", "$175,000+"]
    r = answers.apply_salary_floor(L(ws, "What are your salary expectations?", opts), 155000, opts)
    assert r["option"] == "$150,000 - $175,000"
    other = L(ws, "Are you located in the New York City area?", ["Yes", "No"])
    assert answers.apply_salary_floor(other, 155000)["answer"] == "No"


def test_final_check_salary_uses_floor(ws):
    page = "Desired salary: 155000"
    assert any("Salary on page" in p for p in answers._page_flags(ws.profile(), page))
    assert not any("Salary on page" in p for p in answers._page_flags(ws.profile(), page, "155000"))


# 7. Workday skills: master resume only
def test_master_skills_and_filter(ws, tmp_path):
    from jobhunter import autoapply
    m = ws.master() or {}
    m["skills"] = {"primary": {"Cloud": ["Microsoft Azure (primary)", "Amazon Web Services (AWS)", "GCP"],
                               "IaC": ["Terraform", "Ansible"], "CI/CD": ["Argo CD / GitOps"]}, "secondary": ["Go"]}
    save_json(ws.profile_dir / "master_resume.json", m)
    allowed = autoapply.master_skills(ws)
    for k in ("microsoft azure", "aws", "amazon web services", "terraform", "argo cd", "gitops", "go"):
        assert k in allowed, k
    for bad in ("go gauges", "gcp dataflow", "ansible tower", "aws vpn"):
        assert autoapply.skill_key(bad) not in allowed
    folder = tmp_path / "app"
    folder.mkdir()
    save_json(folder / "tailored.json", {"skills": {"Cloud": ["Microsoft Azure (primary)", "Kubernetes Operators"], "IaC": ["Terraform"]}})
    assert autoapply._skills(folder, allowed) == ["Microsoft Azure", "Terraform"]


def _node(code):
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    return subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, timeout=60)


def test_wd_combo_text_is_valid_js(tmp_path):
    from jobhunter import autoapply
    s = autoapply.wd_combo_text("async (p) => []", "async (p) => ['100%']", "async (p) => 'AT REVIEW'", ["terraform"], ["Terraform"], "C:/x/Resume_A.pdf")
    for k in ("__MYINFO__", "__EXP__", "__AUTO__", "__ALLOWED__", "__REQ__", "__RESUME__", "__RNAME__", "__START__"):
        assert k not in s
    f = tmp_path / "combo.mjs"
    f.write_text("const f = (" + s + "\n);\n", encoding="utf-8")
    import shutil
    import subprocess
    if not shutil.which("node"):
        pytest.skip("node not installed")
    r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_start_formats():
    from jobhunter import autoapply
    f = autoapply.start_formats()
    d = date.today() + timedelta(days=14)
    assert f["mmddyyyy"] == d.strftime("%m%d%Y") and f["iso"] == d.isoformat() and f["mdy"] == d.strftime("%m/%d/%Y")


# 12. tab picker matches the job URL
def test_job_key():
    runner = (Path(__file__).resolve().parents[1] / "jobhunter" / "runner" / "jobkey.mjs").as_uri()
    urls = ["https://t.wd5.myworkdayjobs.com/en-US/Ext/job/Denver/Cloud-Engineer_R123/apply",
            "https://t.wd5.myworkdayjobs.com/en-US/Ext/job/Denver/Cloud-Engineer_R123/apply/applyManually?s=1",
            "https://job-boards.greenhouse.io/acme/jobs/4412", ""]
    r = _node(f"import {{ jobKey }} from '{runner}'; console.log(JSON.stringify({json.dumps(urls)}.map(jobKey)));")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["Cloud-Engineer_R123", "Cloud-Engineer_R123", "jobs/4412", ""]


# 13. prepare never reuses another job's folder
def test_prepare_suffixes_folder_of_other_job(ws):
    from jobhunter import applications
    rows = [{"job_id": "wd:acme:R100", "company": "Acme", "title": "Cloud Engineer", "status": "applied", "url": "u1"},
            {"job_id": "wd:acme:R200", "company": "Acme", "title": "Cloud Engineer", "status": "new", "url": "u2"}]
    ws.save_tracker(rows)
    for r in rows:
        save_json(ws.jd / (r["job_id"].replace(":", "_") + ".json"), {"job_id": r["job_id"], "title": r["title"], "company": r["company"], "description": r["job_id"]})
    f1 = applications.prepare(ws, "wd:acme:R100")
    before = (f1 / "job.json").read_text(encoding="utf-8")
    f2 = applications.prepare(ws, "wd:acme:R200")
    assert f1 != f2 and f2.name.endswith("_R200")
    assert (f1 / "job.json").read_text(encoding="utf-8") == before
    assert load_json(f2 / "job.json")["job_id"] == "wd:acme:R200"
    # the applied job's own folder is not rewritten either
    save_json(ws.jd / "wd_acme_R100.json", {"job_id": "wd:acme:R100", "description": "CHANGED"})
    applications.prepare(ws, "wd:acme:R100")
    assert (f1 / "job.json").read_text(encoding="utf-8") == before


def test_prepare_legacy_folder_owned_by_other_job_json(ws):
    from jobhunter import applications
    ws.save_tracker([{"job_id": "gh:acme:2", "company": "Acme", "title": "SRE", "status": "new", "url": "u"}])
    legacy = ws.apps / "Acme_SRE"
    legacy.mkdir(parents=True)
    save_json(legacy / "job.json", {"job_id": "gh:acme:1"})
    f = applications.prepare(ws, "gh:acme:2")
    assert f.name == "Acme_SRE_2" and load_json(legacy / "job.json")["job_id"] == "gh:acme:1"


# 14. mail scan ignores self-generated mails
def test_self_generated_mail():
    from jobhunter import responses
    assert responses.is_self_generated({"addr": "workday@otp.workday.com"}, "Verify your candidate account")
    assert responses.is_self_generated("noreply@acme.com", "Reset your password for your candidate account")
    assert responses.is_self_generated("no-reply@greenhouse.io", "Security code for your application to Acme")
    assert not responses.is_self_generated("recruiting@acme.com", "Next steps: schedule your interview")
    assert not responses.is_self_generated("noreply@acme.com", "Please complete your assessment")


def test_process_skips_self_generated(ws):
    from datetime import datetime, timezone
    from jobhunter import responses
    ws.save_tracker([{"job_id": "wd:acme:R1", "company": "Acme", "title": "SRE", "status": "applied", "url": "https://acme.wd5.myworkdayjobs.com/x"}])
    mail = {"message_id": "m1", "sender": responses.sender_info("Acme <acme@myworkday.com>"),
            "subject": "Reset your password for your candidate account", "body": "reset your password", "when": datetime.now(timezone.utc)}
    out = responses.process(ws, [mail], dry_run=True, state={})
    assert out["processed"] == 0


# 15. Workday throttle
def test_wait_turn_spacing(ws):
    from jobhunter import throttle
    clock = {"t": 1000.0}
    slept = []
    sleep = lambda s: (slept.append(s), clock.__setitem__("t", clock["t"] + s))
    now = lambda: clock["t"]
    assert throttle.wait_turn(ws, "workday", 60, job="A", sleep=sleep, now=now) == 0
    assert throttle.wait_turn(ws, "workday", 60, job="A", sleep=sleep, now=now) == 0   # same job: no wait
    clock["t"] += 10
    assert throttle.wait_turn(ws, "workday", 60, job="B", sleep=sleep, now=now) == 50
    assert slept == [50]


class _R:
    def __init__(self, code, ra=None):
        self.status_code, self.headers = code, ({"Retry-After": ra} if ra else {})


def test_backoff_retries_then_succeeds():
    from jobhunter import throttle
    slept = []
    b = throttle.Backoff(min_gap=0, sleep=slept.append, now=lambda: 0.0)
    seq = iter([_R(429), _R(429, "100"), _R(200)])
    assert b.call(lambda: next(seq), "https://acme.wd5.myworkdayjobs.com/x").status_code == 200
    assert len(slept) == 2 and 15 <= slept[0] < 19 and slept[1] >= 100


def test_backoff_global_stop():
    from jobhunter import throttle
    b = throttle.Backoff(min_gap=0, max_retries=1, global_stop=3, sleep=lambda s: None, now=lambda: 0.0)
    for _ in range(2):
        with pytest.raises(throttle.RateLimited):
            b.call(lambda: _R(429), "https://a.wd1.myworkdayjobs.com/x")
    assert b.stopped
    with pytest.raises(throttle.RateLimited):
        b.call(lambda: _R(200), "https://b.wd1.myworkdayjobs.com/x")


# apply-queue
def test_apply_queue(ws):
    from jobhunter import applyqueue
    t = date.today().isoformat()
    ws.save_tracker([
        {"job_id": "wd:acme:1", "company": "Acme", "title": "A", "status": "tailored", "url": "https://acme.wd5.myworkdayjobs.com/x/job/a_1", "score": "90"},
        {"job_id": "gh:beta:1", "company": "Beta", "title": "B", "status": "tailored", "url": "https://job-boards.greenhouse.io/beta/jobs/1", "score": "50"},
        {"job_id": "gh:beta:2", "company": "Beta", "title": "C", "status": "tailored", "url": "https://job-boards.greenhouse.io/beta/jobs/2", "score": "40"},
        {"job_id": "gh:gamma:1", "company": "Gamma", "title": "D", "status": "applied", "url": "https://job-boards.greenhouse.io/gamma/jobs/1", "date_applied": t},
        {"job_id": "wd:delta:1", "company": "Delta", "title": "E", "status": "tailored", "url": "https://delta.wd1.myworkdayjobs.com/x/job/e_1"},
        {"job_id": "gh:beta:0", "company": "Beta", "title": "Z", "status": "applied", "url": "https://job-boards.greenhouse.io/beta/jobs/0", "date_applied": t},
    ])
    calls = []
    results = {"gh:beta:1": {"status": "applied"}, "gh:beta:2": {"status": "needs_answers", "questions": [{"q": "Why us?"}]},
               "wd:acme:1": {"status": "rate_limited", "detail": "429"}, "wd:delta:1": {"status": "applied"}}

    def fake_apply(w, jid, submit=None):
        calls.append(jid)
        if results[jid]["status"] == "applied":
            w.set_fields(jid, status="applied", date_applied=t)
        return results[jid]
    out = applyqueue.run(ws, apply_fn=fake_apply, log=lambda m: None)
    assert calls == ["gh:beta:1", "wd:acme:1"]
    assert "gh:beta:2" not in calls                      # Beta hit the 2-per-day cap after gh:beta:1
    assert calls.index("wd:acme:1") > calls.index("gh:beta:1")   # Workday last
    assert "wd:delta:1" not in calls                     # Workday stopped after the 429
    assert [i["job_id"] for i in out["applied"]] == ["gh:beta:1"]
    assert out["failed"][0]["status"] == "rate_limited"
    assert {s["job_id"] for s in out["skipped"]} >= {"gh:beta:2", "wd:delta:1"}
    assert "gh:gamma:1" not in calls


# 11. Greenhouse optional education years left blank
def test_gh_fill_optional_dates_guard():
    from jobhunter import autoapply
    src = "async (page) => {\n  for (const l of labels) {\n    try {\n" + autoapply.GH_ANCHOR + "\n    } catch (e) {}\n  }\n}"
    out = autoapply.gh_fill_text(src)
    assert "optional date left blank" in out and out.index("optional date left blank") < out.index(autoapply.GH_ANCHOR)
    assert autoapply.gh_fill_text(out) == out                  # idempotent
    assert autoapply.gh_fill_text("no anchor here") == "no anchor here"
    import re
    rx = re.search(r"if \(/(.+?)/i\.test\(lab\)\)", autoapply.GH_OPTIONAL_DATES).group(1)
    for lab in ("Start date year", "End date month", "Graduation year"):
        assert re.search(rx, lab, re.I)
    for lab in ("Start date", "When can you start?", "Current Company"):
        assert not re.search(rx, lab, re.I)


# 16. free-text fields never get a bare Yes/No
def test_free_text_never_bare_yes_no(ws):
    bank = load_json(ws.profile_dir / "answer_bank.json")
    # over-broad learned Yes answers that used to land in free-text boxes
    bank["answers"] += [{"id": "x_city", "patterns": ["(?=.*\\bcity)(?=.*\\blocated)"], "source": "user_correction", "answer": "Yes", "example": "Is the city you are located in within 50 miles?"},
                        {"id": "x_years", "patterns": ["(?=.*\\byears)(?=.*\\bexperience)"], "source": "user_correction", "answer": "Yes", "example": "Do you have 5+ years experience?"},
                        {"id": "x_country", "patterns": ["(?=.*\\bcountry)(?=.*\\bwhat)"], "source": "user_correction", "answer": "Yes", "example": "x"}]
    save_json(ws.profile_dir / "answer_bank.json", bank)
    p = ws.profile()
    p["experience"] = {"years_total": 7}
    save_json(ws.profile_dir / "profile.json", p)
    assert L(ws, "What city are you located in?")["answer"].lower().startswith("lakewood")
    assert L(ws, "Years of experience")["answer"] == "7"
    assert L(ws, "What country are you located in?")["answer"] == "United States"
    # the Yes/No question itself keeps its Yes
    assert L(ws, "Do you have 5+ years experience?")["answer"] == "Yes"


def test_metro_from_profile(ws):
    assert L(ws, "Nearest metro area")["status"] != "ok" or L(ws, "Nearest metro area")["answer"] not in ("Yes", "No")
    p = ws.profile()
    p["personal"]["metro_area"] = "Denver, CO"
    save_json(ws.profile_dir / "profile.json", p)
    assert L(ws, "Nearest metro")["answer"] == "Denver, CO"


# 17. other-country work authorization
def test_other_country_work_auth(ws):
    p = ws.profile()
    p["work_authorization"]["citizenship"] = "India"
    save_json(ws.profile_dir / "profile.json", p)
    assert L(ws, "Are you legally authorized to work in Canada?", ["Yes", "No"])["option"] == "No"
    assert L(ws, "Will you require visa sponsorship to work in Canada?", ["Yes", "No"])["option"] == "Yes"
    assert L(ws, "Are you authorized to work in India?", ["Yes", "No"])["option"] == "Yes"
    assert L(ws, "Are you legally authorized to work in the United States?", ["Yes", "No"])["option"] == "Yes"
    assert answers.foreign_country("Are you authorized to work in Canada? Let us know.") == "canada"
    assert answers.foreign_country("Are you authorized to work in the US or Canada?") is None


# 18. previously applied: from the tracker
def test_prior_application_from_tracker(ws):
    from jobhunter import autoapply
    ws.save_tracker([{"job_id": "a1", "company": "Acme, Inc.", "title": "SRE", "status": "applied", "date_applied": "2026-12-01"},
                     {"job_id": "a2", "company": "Acme Inc", "title": "Cloud", "status": "tailored"},
                     {"job_id": "b1", "company": "Beta", "title": "SRE", "status": "tailored"}])
    post = autoapply._answer_post(ws)
    autoapply._CTX.clear(); autoapply._CTX.update(company="Acme Inc", job_id="a2")
    r = post("/lookup", {"q": "Previously applied to this company?", "options": ["Yes", "No"]})
    assert (r["source"], r["option"]) == ("tracker", "Yes")
    r = post("/lookup", {"q": "Have you applied to Acme before?", "options": ["I have applied before", "I have not previously applied"]})
    assert r["option"] == "I have applied before" or r["answer"] == "Yes"
    autoapply._CTX.clear(); autoapply._CTX.update(company="Beta", job_id="b1")
    r = post("/lookup", {"q": "Have you ever applied to Beta?", "options": ["Yes", "No"]})
    assert (r["source"], r["option"]) == ("tracker", "No")
    assert autoapply._prior_application(ws, "Have you ever worked for or applied to Beta?") is None
    autoapply._CTX.clear()


# A. overnight Workday-only search
def test_backoff_shared_spacing():
    from jobhunter import throttle
    clock = {"t": 0.0}
    slept = []
    b = throttle.Backoff(min_gap=60, jitter=30, shared=True, sleep=lambda s: (slept.append(s), clock.__setitem__("t", clock["t"] + s)), now=lambda: clock["t"])
    for host in ("a", "b", "c"):
        b.call(lambda: _R(200), f"https://{host}.wd1.myworkdayjobs.com/x")
    assert len(slept) == 2 and all(60 <= s <= 90 for s in slept)


def test_run_fetch_only_and_exclude(monkeypatch):
    from jobhunter import search
    seen = []
    monkeypatch.setitem(search.FETCHERS, "workday", lambda t, cfg: (seen.append(("workday", t)), [])[1])
    monkeypatch.setitem(search.FETCHERS, "greenhouse", lambda t, cfg: (seen.append(("greenhouse", t)), [])[1])
    comps = {"workday": ["acme.wd1/Ext"], "greenhouse": ["beta"]}
    search.run_fetch(comps, {}, only_ats=["workday"])
    assert seen == [("workday", "acme.wd1/Ext")]
    seen.clear()
    search.run_fetch(comps, {}, exclude_ats=["workday"])
    assert seen == [("greenhouse", "beta")]


def test_slow_mode_settings():
    from jobhunter import search
    b = search.slow_mode({})
    assert b.shared and b.min_gap == 60 and b.jitter == 30 and search.WD_BACKOFF is b
    search.WD_BACKOFF = search.Backoff(min_gap=1.5)


# B. your-browser
def test_your_browser(ws):
    from jobhunter import yourbrowser
    folder = ws.apps / "Acme_SRE"
    folder.mkdir(parents=True)
    (folder / "Resume_Jane_Doe_Acme.pdf").write_bytes(b"%PDF")
    (folder / "CoverLetter_Jane_Doe_Acme.pdf").write_bytes(b"%PDF")
    save_json(folder / "job.json", {"job_id": "lv:acme:1", "salary": "$160,000-$190,000"})
    ws.save_tracker([
        {"job_id": "lv:acme:1", "company": "Acme", "title": "SRE", "status": "blocked", "apply_url": "https://jobs.lever.co/acme/1",
         "folder": "applications/Acme_SRE", "notes": ""},
        {"job_id": "li:2", "company": "Beta Corp", "title": "Cloud Engineer", "status": "blocked", "url": "https://www.linkedin.com/jobs/view/2", "notes": "LinkedIn-only (no company site)"},
        {"job_id": "wd:gamma:3", "company": "Gamma", "title": "DevOps", "status": "blocked", "notes": ""},
        {"job_id": "gh:delta:4", "company": "Delta", "title": "Ops", "status": "blocked", "notes": ""},
        {"job_id": "x:5", "company": "Eps", "title": "SRE", "status": "applied", "notes": "hCaptcha"},
    ])
    (ws.root / "BLOCKERS.md").write_text(
        "# Blockers\n\n## Open\n\n### Acme — SRE — added 2026-12-26\n- hCaptcha on Lever submit; form filled. job_id lv:acme:1\n\n"
        "### Gamma — DevOps\n- Password reset needed. wd:gamma:3\n\n## Resolved\n\n### Delta — Ops\n- Cloudflare check gh:delta:4\n", encoding="utf-8")
    (ws.data / "new_blockers_2026-12-26.md").write_text("## Delta — Ops (gh:delta:4)\n- Sign in with Google required\n- RESOLVED nothing\n", encoding="utf-8")
    res = yourbrowser.write(ws)
    md = (ws.root / "YOUR_BROWSER.md").read_text(encoding="utf-8")
    assert res["by_type"] == {"captcha": 1, "social_signin": 1, "linkedin_only": 1} and res["other_blocked"] == 1
    assert "Resume_Jane_Doe_Acme.pdf" in md and "CoverLetter_Jane_Doe_Acme.pdf" in md and "https://jobs.lever.co/acme/1" in md
    assert "answer 160000" in md                       # posting minimum above the stored 140000
    assert "Gamma - DevOps" in md.split("## Other blocked jobs")[1]
    assert "Eps" not in md and "password" not in md.lower().split("## other")[0].replace("password reset", "")


# ---- runner-fixes-2
def _with_master_dates(ws):
    m = ws.master() or {}
    m["experience"] = [{"company": "Contoso LLC", "title": "Engineer", "location": "Denver, CO", "dates": "Apr 2024 - Present"},
                       {"company": "Fabrikam (Client: X)", "title": "Dev", "location": "Remote", "dates": "Jun 2018 - Oct 2020"}]
    save_json(ws.profile_dir / "master_resume.json", m)
    return m


def test_total_years_from_earliest_start(ws):
    _with_master_dates(ws)
    assert answers.total_years(ws, date(2026, 12, 27)) == 8
    assert answers.total_years(ws, date(2026, 5, 1)) == 7
    p = ws.profile()
    p["experience"] = {"years_total": 6, "years_terraform": 5}
    save_json(ws.profile_dir / "profile.json", p)
    assert L(ws, "Years of experience")["answer"] == str(answers.total_years(ws))
    assert L(ws, "How many years of professional experience do you have?")["answer"] == str(answers.total_years(ws))
    assert L(ws, "Years of experience with Terraform")["answer"] == "5"


def test_referral_free_text(ws):
    p = ws.profile()
    p.setdefault("standard_answers", {})["referred_by_employee"] = "No"
    save_json(ws.profile_dir / "profile.json", p)
    for q in ("Referral", "Who referred you?", "Referred by"):
        assert L(ws, q)["answer"] == "N/A", q


def test_full_address(ws):
    p = ws.profile()
    p["personal"]["address_line1"] = "12 Main St"
    save_json(ws.profile_dir / "profile.json", p)
    assert L(ws, "Address")["answer"] == "12 Main St, Lakewood, Colorado 80226"
    assert L(ws, "Home address")["answer"] == "12 Main St, Lakewood, Colorado 80226"
    assert L(ws, "Address Line 1")["answer"] != "12 Main St, Lakewood, Colorado 80226"
    assert "Main St" not in str(L(ws, "Email address").get("answer"))


@pytest.mark.parametrize("q", ["Can you provide proof of eligibility to work in the United States?",
                               "If hired, can you provide proof of identity and eligibility to work (Form I-9)?",
                               "Are you able to complete the I-9 employment eligibility verification?"])
def test_eligibility_questions_are_us_work_auth(ws, q):
    assert answers.match_question(q)["id"] == "legally_authorized"
    assert L(ws, q, ["Yes", "No"])["option"] == "Yes"
    v = answers.verify_form(ws, [{"label": q, "value": "Yes", "required": True}])
    assert not (v["mismatches"] or v["unknown"]), v


EXP_SRC = """async (page) => {
  const jobs = [
    { t: 'Engineer', c: 'Contoso LLC', l: 'Highlands Ranch, Colorado', from: '042024', cur: true, d: 'x' },
    { t: 'Dev', c: 'Fabrikam (Client: X)', l: 'Clanton, Alabama', from: '062018', to: '102020', d: 'y' },
    { t: 'Other', c: 'Unknown Co', l: 'Keep, Me', from: '012017', to: '022018', d: 'z' },
  ];
  const pick = async (names) => names[0];
  const WE = await pick(['Work Experience', 'Work History (Optional)', 'Work History']);
  return WE;
}"""


def test_exp_text_locations_and_section(ws, tmp_path):
    from jobhunter import autoapply
    out = autoapply.exp_text(EXP_SRC, _with_master_dates(ws))
    assert "l: 'Denver, CO'" in out and "l: 'Remote'" in out and "l: 'Keep, Me'" in out
    assert "Clanton" not in out and "Highlands Ranch" not in out
    assert autoapply.WD_WE_ANCHOR not in out and "employment history" in out
    assert autoapply.exp_text("no anchors", {}) == "no anchors"
    f = tmp_path / "e.mjs"
    f.write_text("const f = (" + out + ");\n", encoding="utf-8")
    import shutil
    import subprocess
    if shutil.which("node"):
        r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr


def test_we_section_name_regex():
    import re
    from jobhunter import autoapply
    assert "(professional |work |employment |relevant )?(experience|history|employment history)" in autoapply.WD_WE_FIND
    js_rx = re.compile(r"^(professional |work |employment |relevant )?(experience|history|employment history)( \(optional\))?$", re.I)
    for n in ("Professional Experience", "Work Experience", "Experience", "Employment History", "Professional Experience (Optional)"):
        assert js_rx.search(n), n
    for n in ("Education", "Work Experience 1"):
        assert not js_rx.search(n), n


# ---------------------------------------------------------------- queue-fixes (2026-12-27)
def test_semantic_relocation_option(ws):
    answers.record(ws, "Are you located within 50 miles of one of our offices?", "No, but willing to relocate", source="user_correction")
    o = answers.choose_option("No, but willing to relocate", ["Yes, I live nearby", "No - open to relocating", "No - remote only"])
    assert o[0] == "No - open to relocating" and o[1].startswith("semantic:")
    assert answers.choose_option("No, but willing to relocate", ["Yes", "No - remote only"])[0] is None
    assert answers.choose_option("No, not willing to relocate", ["No - open to relocating", "No - not open to relocating"])[0] != "No - open to relocating"


def test_semantic_source_option():
    c = answers.choose_option
    assert c("Company careers website", ["Job board", "Careers page", "Social media", "Other"])[0] == "Careers page"
    assert c("Company careers website", ["LinkedIn", "Indeed", "Company Website", "Referral"])[0] == "Company Website"
    assert c("Company careers website", ["Glassdoor", "Friend", "Other"])[0] == "Other"
    assert c("Company careers website", ["Indeed", "Job board website", "Internet search"])[0] == "Internet search"


def test_long_sponsorship_label_verify(ws):
    p = ws.profile(); p.setdefault("work_authorization", {})["requires_sponsorship"] = True; save_json(ws.root / "profile" / "profile.json", p)
    q = ("Will you now or might you in the future require sponsorship for employment visa status or immigration-related support from "
         "Acme? (You should answer yes to this question if you currently hold or are seeking to work for Acme in any non-immigrant "
         "status, such as F-1 CPT, F-1 OPT, F-1 STEM OPT, H-1B, J-1, L-1, O-1, TN, E-3 or any other nonimmigrant status requiring "
         "employer support or assistance")
    answers.record(ws, "Will you now or in the future require sponsorship?", "Yes, now", source="user_correction")
    opts = ["No, I will not require sponsorship", "Yes, I may require sponsorship for employment"]
    r = L(ws, q, opts)
    assert r["option"] == "Yes, I may require sponsorship for employment"
    v = answers.verify_form(ws, [{"label": q, "value": "Yes, I may require sponsorship for employment", "required": True}])
    assert not v["mismatches"]
    v = answers.verify_form(ws, [{"label": q, "value": "No, I will not require sponsorship", "required": True}])
    assert v["mismatches"]


def test_resolve_ats():
    from jobhunter import autoapply as a
    R = lambda **k: a.resolve_ats({"job_id": "x", **k})
    assert R(url="https://www.example.com/careers/1?gh_jid=123")[0] == "greenhouse"
    assert R(job_id="gh:beta:9", url="https://www.linkedin.com/jobs/view/1", ats="linkedin")[:2] == ("greenhouse", "https://job-boards.greenhouse.io/beta/jobs/9")
    assert R(job_id="ab:org:5930fed9-c4f6-43c3-87be-3402c2c46489", url="https://org.example/careers?ashby_jid=5930fed9-c4f6-43c3-87be-3402c2c46489")[:2] \
        == ("ashby", "https://jobs.ashbyhq.com/org/5930fed9-c4f6-43c3-87be-3402c2c46489")
    assert R(url="https://org.example/careers?ashby_jid=abc", ats="other")[0] == "ashby" and R(url="https://org.example/careers?ashby_jid=abc")[2]
    assert R(url="https://x.wd5.myworkdayjobs.com/en-US/ext/job/a_1", apply_url="https://www.linkedin.com/jobs/view/2")[0] == "workday"
    assert R(url="https://jobs.lever.co/acme/123")[0] == "lever"
    assert R(url="https://www.amazon.jobs/en/jobs/1")[0] == "amazon"
    ats, _, why = R(url="https://www.linkedin.com/jobs/view/2", ats="linkedin-alert")
    assert ats == "linkedin" and "LinkedIn" in why
    assert "careers.acme.example" in R(url="https://careers.acme.example/job/1", ats="other")[2]


def test_apply_queue_no_runner(ws):
    from jobhunter import applyqueue
    ws.save_tracker([
        {"job_id": "li:1", "company": "A", "title": "A", "status": "tailored", "url": "https://www.linkedin.com/jobs/view/1", "ats": "linkedin"},
        {"job_id": "am:1", "company": "Amazon", "title": "B", "status": "tailored", "url": "https://www.amazon.jobs/en/jobs/1", "ats": "amazon"},
        {"job_id": "wk:1", "company": "C", "title": "C", "status": "tailored", "url": "https://jobs.workable.com/view/abc", "ats": "other"},
        {"job_id": "x:1", "company": "D", "title": "D", "status": "tailored", "url": "https://d.example/careers/x?gh_jid=77", "ats": "other"},
        {"job_id": "ab:e:1", "company": "E", "title": "E", "status": "tailored", "url": "https://jobs.ashbyhq.com/e/1", "ats": "ashby"},
    ])
    calls = []

    def fake_apply(w, jid, submit=None):
        calls.append(jid)
        return {"status": "needs_claude", "detail": "unclear page"} if jid == "ab:e:1" else {"status": "ready"}
    out = applyqueue.run(ws, apply_fn=fake_apply, log=lambda m: None, limit=2)
    assert calls == ["x:1", "ab:e:1"]                    # only runner sites opened; skipped ones don't use up --limit
    assert {i["job_id"] for i in out["skipped_no_runner"]} == {"li:1", "wk:1"}
    assert all(i["reason"] for i in out["skipped_no_runner"])
    assert [i["job_id"] for i in out["needs_claude"]] == ["am:1", "ab:e:1"]
    assert not out["failed"] and out["counts"]["skipped_no_runner"] == 2


# ---------------------------------------------------------------- runner-fixes-3 (2026-12-27)
def test_pronouns_never_address(ws):
    p = ws.profile(); p.setdefault("personal", {}).update(street="12 Main St", city="Lakewood", state="Colorado", zip="80226")
    save_json(ws.root / "profile" / "profile.json", p)
    q = "Please indicate your pronouns and let us know how we should address you."
    assert L(ws, q)["question_id"] != "address_full"
    assert L(ws, "How would you address a conflict with a teammate?")["question_id"] != "address_full"
    assert L(ws, "Address")["question_id"] in ("address_full", "address")
    answers.record(ws, "What are your pronouns?", "She/Her", source="user_correction")
    assert L(ws, q)["answer"] == "She/Her"
    assert not answers.verify_form(ws, [{"label": q, "value": "She/Her"}])["mismatches"]


def test_same_company():
    sc = answers.same_company
    assert sc("Comcast", "Comcast (CC) of Willow Grove") and sc("Acme Inc.", "ACME Corporation")
    assert not sc("American Express", "American Airlines") and not sc("Acme", "Beta") and not sc("", "Acme")


def test_prior_application_variant_names(ws):
    from jobhunter import autoapply as X
    ws.save_tracker([
        {"job_id": "wd:acme:1", "company": "Acme (AC) of Springfield", "title": "SRE 2", "status": "applied", "date_applied": "2026-11-09", "url": "https://acme.wd5.myworkdayjobs.com/x/job/1"},
        {"job_id": "wd:acme:2", "company": "Acme (AC) of Springfield", "title": "Platform Engineer III", "status": "applied", "date_applied": "2026-12-14", "url": "https://acme.wd5.myworkdayjobs.com/x/job/2"},
        {"job_id": "wd:other:3", "company": "Zeta Holdings", "title": "Ops", "status": "applied", "date_applied": "2026-12-01", "url": "https://acme.wd5.myworkdayjobs.com/x/job/3"},
        {"job_id": "man:acme:4", "company": "Acme", "title": "SRE Infra", "status": "tailored", "url": "https://other.example/job/4"},
    ])
    X._CTX.clear(); X._CTX.update(company="Acme", job_id="man:acme:4")
    assert X._prior_application(ws, "Have you ever applied for employment with this company?") == (True, 2)
    d = X._prior_detail(ws, "When and where?")
    assert d.startswith("December 2026, online application for Platform Engineer III; November 2026")
    # same Workday tenant counts even under another company name
    X._CTX.update(company="Zeta Holdings", job_id="wd:other:3")
    assert X._prior_application(ws, "Have you ever applied for employment with this company?")[0] is True
    X._CTX.clear()


def test_company_scoped_answers(ws):
    try:
        answers.CONTEXT["company"] = "Plaid"
        answers.record(ws, "Preferred Location", "Seattle Office", source="profile_fact", company="Plaid")
        assert L(ws, "Preferred Location", ["Seattle Office", "Remote"])["option"] == "Seattle Office"
        answers.CONTEXT["company"] = "Acme"
        assert L(ws, "Preferred Location", ["Seattle Office", "Remote"])["option"] != "Seattle Office"
        # unscoped office answer: only for the employer its note names
        answers.record(ws, "Which office would you like to work from?", "Austin Office", source="profile_fact", note="Beta 2026-12-01")
        assert L(ws, "Which office would you like to work from?", ["Austin Office", "Remote"])["option"] != "Austin Office"
        answers.CONTEXT["company"] = "Beta Inc"
        assert L(ws, "Which office would you like to work from?", ["Austin Office", "Remote"])["option"] == "Austin Office"
        # final_review uses the review's company
        r = answers.final_review(ws, {"company": "Acme", "fields": [{"label": "Preferred Location", "value": "Seattle Office"}]})
        assert answers.CONTEXT["company"] == "Beta Inc"   # restored afterwards
    finally:
        answers.CONTEXT["company"] = ""


def test_experience_location_readback(ws):
    m = ws.master(); m["experience"] = [{"company": "Acme Corp", "title": "Engineer", "location": "Remote", "dates": "Jun 2023 - Feb 2024"},
                                        {"company": "Beta Ltd", "title": "Dev", "location": "Pune, India", "dates": "Jan 2020 - May 2023"}]
    save_json(ws.root / "profile" / "master_resume.json", m)
    page = "Work Experience 1\nJob Title\nEngineer\nCompany\nAcme Corp\nLocation\nClanton, Alabama\nFrom\n06/2023\n" \
           "Work Experience 2\nJob Title\nDev\nCompany\nBeta Ltd\nLocation\nPune\n"
    probs = answers.experience_location_problems(ws, page)
    assert len(probs) == 1 and "Clanton" in probs[0]
    assert any("Clanton" in p for p in answers.final_review(ws, {"company": "X", "fields": [], "page_text": page})["problems"])
    assert not answers.experience_location_problems(ws, page.replace("Clanton, Alabama", "Remote"))


# ---------------------------------------------------------------- runner-fixes-4 (2026-12-27)
def _needs_sponsor(ws):
    p = ws.profile(); wa = p.setdefault("work_authorization", {})
    wa.update(requires_sponsorship_now_or_future="Yes", unrestricted_authorization="No", authorized_to_work_in_us="Yes")
    save_json(ws.root / "profile" / "profile.json", p)


def test_permanent_authorization_is_no(ws):
    _needs_sponsor(ws)
    for q in ("Are you permanently authorized to work in the United States?", "Do you have permanent work authorization in the U.S.?",
              "Are you authorized to work in the US on a permanent basis?"):
        r = L(ws, q, ["Yes", "No"])
        assert r["question_id"] == "auth_unrestricted" and r["option"] == "No", (q, r)
        assert answers.verify_form(ws, [{"label": q, "value": "Yes"}])["mismatches"]
    assert L(ws, "Are you legally authorized to work in the United States?", ["Yes", "No"])["option"] == "Yes"


def test_posting_blocker_skips(ws):
    from jobhunter import autoapply as X, search
    _needs_sponsor(ws)
    rules = search.hard_skip_rules(ws, {})
    assert search.hard_skip_reason(rules, "SRE", "Note: we can't sponsor or accept H-1B visas.")
    assert search.hard_skip_reason(rules, "SRE", "Permanent work authorization required.")
    assert not search.hard_skip_reason(rules, "SRE", "We sponsor H-1B visas.")
    f = ws.root / "applications" / "Acme_SRE"; f.mkdir(parents=True)
    (f / "JD.md").write_text("Great role. Candidates must have permanent work authorization in the US.", encoding="utf8")
    assert "permanent" in X._posting_blocker(ws, {"job_id": "x"}, f)
    (f / "JD.md").write_text("Great role. We sponsor visas.", encoding="utf8")
    assert X._posting_blocker(ws, {"job_id": "x"}, f) is None


def test_consent_policy_and_tick(ws):
    p = ws.profile(); p["consent_policy"] = {"terms_and_conditions": "preauthorized"}; save_json(ws.root / "profile" / "profile.json", p)
    r = L(ws, "I consent to the processing of my personal data for recruitment purposes")
    assert r["status"] == "ok" and r["tick"] and r["source"] == "consent_policy"
    assert L(ws, "Please review our privacy notice and confirm", ["Confirm"])["option"] == "Confirm"
    for q in ("I consent to Acme using AI tools to screen my application", "I agree to the Mutual Arbitration Agreement",
              "I agree to receive marketing emails"):
        assert L(ws, q).get("source") != "consent_policy", q
    p["consent_policy"] = {"terms_and_conditions": "ask"}; save_json(ws.root / "profile" / "profile.json", p)
    assert L(ws, "I consent to the processing of my personal data for recruitment purposes").get("source") != "consent_policy"
    # a bank answer "I acknowledge" on a checkbox ticks it (no options) and keeps its text
    answers.record(ws, "I have read the Candidate Privacy Notice", "I acknowledge")
    r = L(ws, "I have read the Candidate Privacy Notice")
    assert r["answer"] == "I acknowledge" and r.get("tick")


def test_gh_fill_tick_patch():
    from jobhunter import autoapply as X
    src = "if (" + X.GH_TICK_OLD + ") { await l.click(); }"
    assert X.GH_TICK_NEW in X.gh_fill_text(src)
    ash = (Path(X.__file__).parent / "runner" / "ash_fill.js").read_text(encoding="utf8")
    assert "a.tick ||" in ash


def test_fallback_sources(ws):
    _needs_sponsor(ws)
    data = answers.load_answers(ws)
    data.setdefault("answers", []).extend([
        {"id": "custom_ex_zeta", "patterns": ["(?=.*\\bex)(?=.*\\bzeta)(?=.*\\bemployee)"], "source": "inferred", "answer": "No"},
        {"id": "auth_unrestricted", "patterns": ["unrestricted"], "source": "inferred", "answer": "Yes"},
        {"id": "essay_why_company", "patterns": ["(?=.*\\bwhy)(?=.*\\binterested)(?=.*\\briverco)"], "source": "claude_from_master",
         "answer": "Because RiverCo ...", "note": "RiverCo"},
        {"id": "custom_proudest", "patterns": ["(?=.*\\bproudest)(?=.*\\bachievement)"], "source": "claude_from_master", "answer": "ISO 27001 ..."},
    ])
    save_json(ws.profile_dir / "answer_bank.json", data)
    try:
        answers.CONTEXT["company"] = "Acme"
        assert L(ws, "Are you an ex-Zeta employee?", ["Yes", "No"])["option"] == "No"
        assert L(ws, "Do you have unrestricted authorization to work in the US?", ["Yes", "No"])["option"] == "No"   # never from inferred
        assert L(ws, "What is your proudest achievement?")["answer"] == "ISO 27001 ..."
        assert L(ws, "Why are you interested in this role at RiverCo?")["status"] == "GENERATE_ESSAY"   # written for RiverCo, not Acme
        answers.CONTEXT["company"] = "RiverCo"
        assert L(ws, "Why are you interested in this role at RiverCo?")["answer"] == "Because RiverCo ..."
        assert L(ws, "Tell us about a time you automated a manual process.")["status"] == "GENERATE_ESSAY"
    finally:
        answers.CONTEXT["company"] = ""


def test_essays_route_to_needs_claude(ws):
    from jobhunter import autoapply as X

    class R:
        def __init__(s):
            s.ws, s.row = ws, {"job_id": "j", "company": "Acme", "title": "SRE"}

        def done(s, status, **kw):
            return {"status": status, **kw}
    r = X._needs_done(R(), [{"q": "Why do you want to work at Acme?", "status": "GENERATE_ESSAY"}], how="x")
    assert r["status"] == "needs_claude" and r["essays"][0]["q"].startswith("Why")
    r = X._needs_done(R(), [{"q": "Why do you want to work at Acme?", "status": "GENERATE_ESSAY"}, {"q": "T-shirt size", "status": "ASK_USER"}])
    assert r["status"] == "needs_answers" and len(r["questions"]) == 1 and len(r["essays"]) == 1
