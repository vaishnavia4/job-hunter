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
