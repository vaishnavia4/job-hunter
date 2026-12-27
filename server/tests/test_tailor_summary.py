"""Prescreen candidate summary: every skill name reaches the prompt (Encompass was cut off by a 1500-char JSON slice)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobhunter import tailor  # noqa: E402


def _master(n_filler=200):
    return {"headline_default": "Cloud Engineer", "summary_default": "Builds platforms.",
            "experience": [{"title": "Engineer", "company": "Contoso"}],
            "skills": {"primary": {"Cloud": ["Microsoft Azure (primary)", "AWS"],
                                   "Filler": [f"Tool number {i} (with details)" for i in range(n_filler)]},
                       "secondary": ["AWS", "Encompass (ICE Mortgage) integrations (confirmed by someone 2026-12-26)"]},
            "certifications": [{"name": "AZ-104"}, "CKA"]}


def test_all_skills_reach_summary():
    s = tailor._summary(_master(60))
    assert "Encompass (ICE Mortgage) integrations" in s     # last skill, far past the old 1500-char cut
    assert "confirmed by" not in s                          # bookkeeping notes dropped
    assert s.count("AWS") == 1                              # deduplicated
    line = s.split("Skills:")[1].split("\n")[0]
    assert '{"' not in line and "Filler" not in line and "secondary" not in line   # names only, no JSON / category keys
    assert "Headline: Cloud Engineer" in s and "Summary: Builds platforms." in s     # *_default keys
    assert "Certifications: AZ-104, CKA" in s


def test_budget_keeps_every_name_when_possible():
    text = tailor.skill_names(_master(200)["skills"], budget=4000)
    assert len(text) <= 4000
    assert "Encompass" in text and "Tool number 199" in text and "(with details)" not in text


def test_budget_last_resort_marks_dropped():
    text = tailor.skill_names(_master(2000)["skills"], budget=1000)
    assert len(text) <= 1000 + 20 and text.endswith("more)")
