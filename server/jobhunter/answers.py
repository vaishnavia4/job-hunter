"""Answer bank: deterministic answers for application questions, learned from the user.

Resolution order for a question label:
  1. LEARNED answers in <workspace>/profile/answer_bank.json (source user_correction / user_filled / profile_fact = a fact derivable from her profile/master resume, recorded with a note) whose patterns match
  2. the canonical question bank (templates/question_bank.json, first matching entry wins)
       -> the workspace answer_bank entry with that id (source setup), else profile.json[profile_key]
  3. unknown -> ASK_USER  (then record_answer so it's never asked again)

Options matching is subgroup-aware: options_hint (most specific first) is tried before anything generic, and a
generic substring that hits several options (e.g. 'Asian' in 'East Asian'/'South Asian') is AMBIGUOUS, never a
silent first match.
"""
import json
import re
from datetime import date

from .workspace import TEMPLATES, Workspace, load_json, save_json

STATUS_OK, ASK, TICK, ESSAY, AMBIG = "ok", "ASK_USER", "USER_MUST_TICK", "GENERATE_ESSAY", "AMBIGUOUS_OPTIONS"
HAND = "HAND_TO_USER"
# Questions that ask whether an AI agent / automated tool is filling or submitting the application. These are never
# answered from the bank: the agent fills everything else, stops before Submit and hands the form to the user, who
# either submits it themselves (then "a human submitted it" is true) or lets the agent answer truthfully ("Yes").
AI_AGENT_RX = re.compile(
    r"\b(ai|a\.i\.|artificial intelligence|automated|autonomous|llm|gpt|chatbot|bot)\b[^.?]{0,60}\b(agent|assistant|tool|system|software|bot)s?\b"
    r"[^.?]{0,120}\b(apply|applying|application|submit|submitting|complet|fill|on behalf)"
    r"|\b(complet|fill|submit|prepar)\w*[^.?]{0,40}\b(using|with|by|via)\b[^.?]{0,30}\b(ai|a\.i\.|automated|autonomous|bot|llm|gpt|artificial intelligence)\b"
    # "...acting in an official capacity on behalf of a candidate for political office" (government-official
    # definitions, Western Union 2026-11-09) is not an AI-agent question
    r"|\bon behalf of (a|the|this) candidate\b(?!\s+for\s+(political|public|elected)\s+office)|\bif you are a human\b|\bhuman submitting\b",
    re.I)
AI_AGENT_NOTE = ("AI-agent disclosure question: never answer from the answer bank. Fill everything else, stop before "
                 "Submit and notify the user. If the user finishes and submits the form themselves, their own answer "
                 "is truthful; if the agent submits, the only truthful answer is that an AI agent is applying.")


# Employer notices about THEIR use of AI to screen applications ("We use Greenhouse's AI-powered Talent Matching tool
# to compare your application ...") are not questions about whether an AI agent is applying.
EMPLOYER_AI_CONSENT_RX = re.compile(
    r"\bi (consent|agree) to [\w&.' -]{1,40}? using (these |its |the )?(ai|artificial intelligence|automated)\b"
    r"|\b[\w&.-]+ (may )?uses? (ai|artificial intelligence|automated tools)\b[^.?]{0,80}\b(screen|evaluat|review|identify|assess|compare|recommend)"
    # "S&P Global requests your consent to use HiredScore, an AI-assisted screening tool, to help evaluate your
    # application" (2026-11-24): the EMPLOYER asks to use its own tool on the application
    r"|\b(requests?|asks? for|seeks?|needs?) your consent to use\b[^.?]{0,80}\b(ai|artificial intelligence|automated)\b[^.?]{0,60}\b(screen|evaluat|review|assess|compare)",
    re.I)
EMPLOYER_AI_NOTICE_RX = re.compile(
    r"\b(we|our (team|company|hiring team|recruiters?)|this (company|employer)|[A-Z][\w&.-]* (uses|leverages))\b[^.?]{0,40}"
    r"\b(use|uses|using|leverage|leverages|may use)\b[^.?]{0,80}"
    r"\b(compare|review|evaluate|screen|assess|match|rank|score|process|analy[sz]e)\b[^.?]{0,40}"
    r"\b(your|candidates?'?|applicants?'?|applications?)\b",
    re.I)


def is_ai_agent_question(text):
    """True when the text asks whether an AI agent / automated tool is applying or submitting.
    Sentences that only announce the EMPLOYER's own use of AI for screening are ignored."""
    t = text or ""
    for sent in re.split(r"(?<=[.?!])\s+|\n+", t):
        if AI_AGENT_RX.search(sent) and not EMPLOYER_AI_NOTICE_RX.search(sent) and not EMPLOYER_AI_CONSENT_RX.search(sent):
            return True
    return False
STOP = set("a an the and or of to in for on at by with your you are is do does did have has will would be been being this that "
           "our we us any please select one which what how if as from it its not no yes can may currently ever".split())
NEG_RX = re.compile(r"\b(no|not|never|n't|haven't|don't|won't)\b")
DECLINE_RX = re.compile(r"decline|prefer not|do not wish|don't wish|not wish to|choose not|rather not")


def norm(s):
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("–", "-").replace("—", "-")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s.rstrip("*").strip()


def pnorm(s):
    """Punctuation-insensitive normal form: lowercase words only, single spaces."""
    return re.sub(r"[^a-z0-9]+", " ", norm(s)).strip()


CAREERS_RX = re.compile(r"^(?:the )?(?:[a-z0-9&.'-]+ )*?(?:careers?|jobs?) (?:website|web site|site|page|webpage|web page)$")  # HPE 2026-11-16: "HPE Careers webpage"


def _canon(s):
    """Canonical form used to compare a stored answer with what is on the page."""
    n = norm(s)
    # "Campus Career Site" / "University career site" are student-recruiting channels, not the company's own site
    if CAREERS_RX.match(n) and not re.search(r"\b(campus|university|college|job board|internal|student)\b", n):
        return "company careers website"
    # one-word option values such as "ThomsonReutersCareerWebsite" (Thomson Reuters 2026-11-23)
    if re.fullmatch(r"[a-z0-9&.'-]{3,40}careers?(website|site|page)", n) and not re.search(r"campus|university|college|student|internal", n):
        return "company careers website"
    return n


def _amount(s):
    """'$140,000+' / '140000' / '140k' -> 140000.0 ; anything else -> None."""
    m = re.fullmatch(r"\$?\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*\+?(?:\s*(?:usd|per year|/yr|annually))?", s)
    if not m or not re.search(r"\d", m[1]):
        return None
    return float(m[1].replace(",", "")) * (1000 if m[2] else 1)


def equivalent(found, expected):
    """True when the page value and the expected answer mean the same thing (verify_form)."""
    nv, ne = norm(found), norm(expected)
    if not nv or not ne:
        return False
    if nv == "checked" and ne in ("yes", "true", "checked", "i agree", "agree"):  # a ticked consent box (Greenhouse review)
        return True
    # ... and the acceptance: "I accept text messages regarding this role from the recruiter." for an answer of "Yes"
    if ne in ("yes", "checked", "i agree") and re.match(r"(yes\b[, ]*)?i (accept|agree|consent|acknowledge)\b", nv):
        return True
    # consent dropdowns spell the refusal out: "I DO NOT consent to S&P Global using HiredScore ..." for an answer of "No"
    if ne in ("no", "no, i do not consent") and re.match(r"(no\b[, ]*)?i (do not|don't) (consent|agree)\b", nv):
        return True
    affirm = ("yes", "true", "checked", "i agree", "agree", "i acknowledge", "acknowledge", "i consent", "i accept", "accept")
    if nv in affirm and ne in affirm:  # consent / acknowledgement boxes: any affirmative wording (GM 2026-11-24)
        return True
    if re.match(r"\d{1,2}[.)]\s+\D", nv):  # numbered options: "1. Woman" (Cisco 2026-11-23)
        return equivalent(re.sub(r"^\d{1,2}[.)]\s+", "", nv), expected)
    if nv == ne or _canon(nv) == _canon(ne):
        return True
    if pnorm(nv) and pnorm(nv) == pnorm(ne):  # punctuation only: "(She, Her, Hers)" = "She/Her/Hers" (Fastly 2026-12-03)
        return True
    # decline variants: "I don't wish to answer" = "Decline to self-identify" = "Prefer not to say"
    if DECLINE_RX.search(nv) and DECLINE_RX.search(ne):
        return True
    # non-veteran variants: "I am not a protected veteran" = "I am not a veteran" = "No military service"
    # ("I identify as a veteran, just not a protected veteran" is NOT a match: it starts with "I identify as")
    nonvet = re.compile(r"^(\d+ ?- ?)?((no, )?(i am )?not a (protected )?veteran|no military service|i have not served|i did not serve|i do not identify as a (protected )?veteran)")
    if nonvet.search(nv) and (nonvet.search(ne) or ne == "no"):
        return True
    # Yes/No "are you authorized to work ... (and can you provide documentation)": her status answer
    # "Can work for any employer" means Yes (sponsorship questions are separate canonical questions)
    if ne.startswith("can work for any employer") and nv == "yes":
        return True
    # "No, I have not" = "No, they have not" (TD self vs family variants of the same No answer)
    if re.match(r"^no,? (i|they|we) (have|has) not\b", nv) and re.match(r"^no,? (i|they|we) (have|has) not\b", ne):
        return True
    # "<Company> Careers" / "<Company> Careers Site" = "Company careers website" (never an "Internal ..." source)
    if re.fullmatch(r"company careers? (web ?site|site)", ne) and re.search(r"\bcareers?( (site|web ?site|page))?$", nv) and not re.search(r"internal|campus|university|student", nv):
        return True
    # background-check statements acknowledged with "I have read the above statement and wish to continue" = Yes
    if ne == "yes" and re.match(r"^i have read (and understand )?the (above )?statement( and wish to continue)?", nv):
        return True
    # "Englewood, CO, USA" = "Englewood, Colorado" (Lever location widget, 2026-11-09)
    _loc = lambda s: re.sub(r",\s*(usa|us|united states( of america)?)$", "", re.sub(r",\s*co\b", ", colorado", s)).strip()
    if "," in nv and "," in ne and _loc(nv) == _loc(ne):
        return True
    # merged work-auth dropdown (authorized any employer / present employer only / currently require sponsorship / ...):
    # Vaishnavi 2026-11-09 "Penn: c" - "I currently require sponsorship to work in this country" answers "legally authorized?"
    if ne == "yes" and nv.startswith("i currently require sponsorship to work in this country"):
        return True
    # "Not Hispanic or Latino" = "No" to "Are you Hispanic or Latino?" (Bloomberg ethnicity dropdown 2026-11-09)
    if {nv, ne} == {"not hispanic or latino", "no"}:
        return True
    # sponsorship phrasings: "Yes, I will require sponsorship" = "Yes - I will require sponsorship now and in the future"
    if re.match(r"^yes\b", nv) and re.match(r"^yes\b", ne) and "sponsor" in nv and "sponsor" in ne:
        return True
    # Yes/No "Are you open to relocation?": a relocation answer of "Anywhere" (open to anywhere in the US) means Yes
    if re.match(r"^(yes\b.*)?anywhere\b", ne) and nv == "yes":
        return True
    # "<company>.com/careers" / "<Company> Careers Page" = "Company careers website"
    if re.search(r"careers? (website|site|page)", ne) and re.search(r"\.com/careers|careers? (website|site|page)|^(corporate|company) (web ?site|site|careers?)$|^[a-z0-9&.\- ]{2,30} web ?site$|^careers? at [a-z0-9&.\- ]{2,40}$", nv) \
            and not re.search(r"\b(job|indeed|linkedin|glassdoor|board|social|search|campus|university|college|internal|student)\b", nv):
        return True
    # affirmation wordings: "I Agree" = "I acknowledge" = "I accept" (never matches a No/decline)
    affirm = re.compile(r"^(yes,? )?i (agree|acknowledge|accept|consent)\b|^(agree|acknowledged?|accept(ed)?)$")
    if affirm.search(nv) and affirm.search(ne):
        return True
    # degree pick lists with abbreviations only (GED/AA/BA/BS/MS...): "BS" satisfies a rule that allows Bachelor of Science
    if re.fullmatch(r"b\.? ?s\.?(c\.?)?", nv) and "bachelor of science" in ne:
        return True
    # "Bachelor of Science (B.S.)" satisfies a rule whose fallback is Bachelor of Science
    if re.match(r"bachelor of science\b", nv) and "bachelor of science" in ne:
        return True
    # generic bachelor's wording ("Bachelors level degree", "Bachelor degree", Equifax "Bachelor's or Equivalent Degree")
    # satisfies "Bachelor's Degree" rules
    if re.fullmatch(r"bachelor['’]?s?( level)?( or equivalent)?( degree)?( or equivalent)?( / college degree.*)?", nv) and re.search(r"bachelor'?s degree", ne):
        return True
    # Workday's standard field-of-study option for Computer Science
    if re.fullmatch(r"computer (and|&) information sciences?", nv) and re.match(r"computer science", ne):
        return True
    # race lists without subgroups: expected "South Asian ..." is satisfied by plain "Asian" (never "American Indian")
    if ne.startswith("south asian") and re.match(r"asian\b", nv):
        return True
    # Bachelor of Engineering abbreviations: "Bachelor of Engineering (BEng)" = "Bachelor of Engineering (B.E.) ..."
    beng = re.compile(r"^bachelor of engineering\b|^b\.? ?e(ng)?\.?$")
    if beng.search(nv) and beng.search(ne):
        return True
    # clearance: a "No" on the page satisfies a stored "None" (no clearance held)
    if {nv, ne} == {"no", "none"}:
        return True
    # relocation: stored "Anywhere"/"Yes" is satisfied by an option that says the candidate is open/willing to relocate
    if ne in ("anywhere", "yes") and re.match(r"(yes\W+)?(i am |i'm )?(open|willing) to relocat", nv):
        return True
    # gender wording: "Woman" = "Female", "Man" = "Male"
    if {nv, ne} in ({"woman", "female"}, {"man", "male"}):
        return True
    # salary brackets: page "125,001 - 150,000" contains the expected amount 140000
    rng = re.fullmatch(r"\$?\s*([\d,]{4,})\s*(?:-|to|\u2013)\s*\$?\s*([\d,]{4,})", str(found).strip())
    amt = _amount(str(expected).strip().lower())
    if rng and amt is not None:
        lo, hi = float(rng[1].replace(",", "")), float(rng[2].replace(",", ""))
        if lo <= amt <= hi:
            return True
    # open-ended salary brackets: page "Greater than $125,000" / "$150,000+" contains the expected amount (Baxter 2026-11-09)
    if amt is not None:
        m = re.match(r"(?:greater than|more than|over|above)\s*\$?\s*([\d,]{4,})|\$?\s*([\d,]{4,})\s*(?:\+|and (?:above|up|over))", str(found).strip().lower())
        if m and amt >= float((m[1] or m[2]).replace(",", "")):
            return True
    # years brackets: page "7-10 years of experience" / "10+ years" contains the expected number of years (8)
    if re.fullmatch(r"\d{1,2}", ne):
        yrs = int(ne)
        m = re.match(r"(\d{1,2})\s*(?:-|to|–)\s*(\d{1,2})\s*(\+\s*)?years?\b", nv)
        if m and int(m[1]) <= yrs <= int(m[2]):
            return True
        m = re.match(r"(\d{1,2})\s*\+\s*years?\b|(more than|over) (\d{1,2}) years?\b", nv)
        if m and yrs >= int(m[1] or m[3]):
            return True
    # yes/no prefixes: "No, I do not have a disability..." = "No"
    for a, b in ((nv, ne), (ne, nv)):
        if b in ("yes", "no") and re.match(re.escape(b) + r"(\W|$)", a):
            return True
    # containment, whole words only and never for tiny values ("BA" must not match inside "Bachelor")
    short, long_ = sorted((nv, ne), key=len)
    if len(short) > 3 and re.search(r"(?<!\w)" + re.escape(short) + r"(?!\w)", long_):
        return True
    rv, re_ = str(found).strip().lower(), str(expected).strip().lower()
    # amounts: "$140,000+" = "140000" = "140k"
    a, b = _amount(rv), _amount(re_)
    if a is not None and a == b:
        return True
    # range options: page "5-10" / "5 to 10 years" / "10+" contains the expected number "6"
    if re.fullmatch(r"\d+(\.\d+)?", re_):
        x = float(re_)
        r = re.fullmatch(r"(\d+)\s*(?:-|–|to)\s*(\d+)(?:\s*years?)?", rv)
        if r and float(r[1]) <= x <= float(r[2]):
            return True
        p = re.fullmatch(r"(\d+)\s*\+(?:\s*years?)?", rv)
        if p and x >= float(p[1]):
            return True
    dv, de = re.sub(r"\D", "", nv), re.sub(r"\D", "", ne)
    return len(dv) >= 7 and dv[-10:] == de[-10:]


def _bank():
    return load_json(TEMPLATES / "question_bank.json", {"questions": []})


def _ws_bank_path(ws):
    return ws.profile_dir / "answer_bank.json"


def load_answers(ws):
    return load_json(_ws_bank_path(ws), {"answers": []})


def _dig(d, path):
    cur = d
    for part in (path or "").split("."):
        if not part:
            return None
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _match_any(patterns, text):
    alt = pnorm(text)
    for p in patterns or []:
        try:
            if re.search(p, text, re.I) or re.search(p, alt, re.I):
                return p
        except re.error:
            if p.lower() in text or p.lower() in alt:
                return p
    return None


# The employer of the form being filled / checked (set by autoapply.apply and final_review). Answer-bank entries with
# "company": "plaid" (or a list) are used only for that employer.
CONTEXT = {"company": ""}
CO_SUFFIX_RX = re.compile(r"\([^)]*\)|\b(inc|llc|l\.l\.c|corp|corporation|co|company|ltd|plc|group|holdings|the|usa|us|na|n\.a)\b\.?")
CO_GENERIC = {"american", "united", "first", "general", "national", "global", "international", "new", "north", "south", "east",
              "west", "bank", "capital", "health", "data", "cloud", "digital", "technologies", "technology", "systems", "solutions"}


def company_words(name):
    return [w for w in re.findall(r"[a-z0-9&]+", CO_SUFFIX_RX.sub(" ", str(name or "").lower())) if w not in ("of", "and", "&")]


def same_company(a, b):
    """'Comcast' = 'Comcast (CC) of Willow Grove' = 'Comcast Corporation'; 'American Express' != 'American Airlines'."""
    wa, wb = company_words(a), company_words(b)
    if not wa or not wb:
        return False
    if "".join(wa) == "".join(wb):
        return True
    return wa[0] == wb[0] and len(wa[0]) >= 4 and wa[0] not in CO_GENERIC


OFFICE_RX = re.compile(r"\b(office|offices|hq|headquarters|campus)\b", re.I)


def _entry_usable(a, label, options=None):
    """Company-specific answers stay with their company: an entry with "company" applies only to that employer; an
    unscoped learned answer naming an office ("Seattle Office", recorded for Plaid) is used only for the employer its
    note/example names."""
    scope = a.get("company") or a.get("companies")
    if scope:
        scope = [scope] if isinstance(scope, str) else list(scope)
        return bool(CONTEXT.get("company")) and any(same_company(c, CONTEXT["company"]) for c in scope)
    if OFFICE_RX.search(str(a.get("answer") or "")):
        # an office is one employer's: usable only when the entry's note/example names the employer being applied to
        co = company_words(CONTEXT.get("company"))
        said = set(re.findall(r"[a-z0-9&]+", (str(a.get("note") or "") + " " + str(a.get("example") or "")).lower()))
        return bool(co) and co[0] in said and len(co[0]) >= 3
    return True


# Answer-bank source policy (runner + MCP lookups):
#   TRUSTED_SOURCES   - learned answers used first: her corrections / fills, profile facts, standing-consent policy
#                       entries, facts copied from profile.json or master_resume.json
#   FALLBACK_SOURCES  - Claude-written entries (inferred from a posting, essays written from master_resume.json): used
#                       only when nothing else answers, never for work authorization / EEO, essays only for the employer
#                       the essay was written for (its pattern names it, or "company")
TRUSTED_SOURCES = ("user_correction", "user_filled", "profile_fact", "policy", "profile", "master_resume")
FALLBACK_SOURCES = ("inferred", "claude_from_master")
NO_FALLBACK_CATEGORIES = ("work_authorization", "eeo", "voluntary_disclosures")
CONSENT_RX = re.compile(r"privacy (notice|policy|statement)|data (protection|processing|privacy)|personal (data|information)|\bgdpr\b"
                        r"|\bccpa\b|terms (and|&) conditions|terms of (use|service)|candidate (privacy|consent)|applicant privacy"
                        r"|retain my (data|information|application)|(store|storing|retention of|process(ing)?) (of )?my (personal )?(data|information)"
                        r"|i (have read|acknowledge|consent|agree|accept)\b|by (checking|submitting|clicking)\b")
CONSENT_EXCLUDE_RX = re.compile(r"\bai\b|artificial intelligence|automated (decision|screening|tools?)|machine learning|\bsms\b|text messag"
                                r"|marketing|newsletter|arbitration|background check|drug|credit check|withdraw|do not (consent|agree)")
AFFIRM_OPT_RX = re.compile(r"^(yes|i agree|agree|i accept|accept|i acknowledge|acknowledged?|i consent|consent|confirm(ed)?|i confirm"
                           r"|i have read|i understand|understood|ok|okay|checked|true)\b")
ESSAY_RX = re.compile(r"^(why|describe|tell us|explain|share|walk us|how (would|do|did) you|what (excites|interests|motivates|draws)"
                      r"|what (is|was|are) (your|the) (biggest|proudest|greatest|most)|give (us )?an example|please (describe|explain|share|tell))"
                      r"|\bin \d+[- ]?\d* (words|sentences)\b|cover letter|\bessay\b")


def _tick_ids():
    return {q["id"] for q in (_bank().get("questions") or []) if q.get("type") == "user_must_tick" or q["id"] in ("privacy_ack", "sms_consent")}


def is_consent_question(text):
    """A privacy-notice / data-processing / terms consent or acknowledgement (her standing consent covers these).
    Employer AI-screening consents, SMS/marketing, arbitration and background checks are not included."""
    t = norm(text)
    return bool(CONSENT_RX.search(t)) and not CONSENT_EXCLUDE_RX.search(t) and not is_ai_agent_question(text)


def consent_answer(prof, text, options=None):
    """Standing consent (profile consent_policy.terms_and_conditions = preauthorized) -> lookup-style dict, else None."""
    pol = str(((prof or {}).get("consent_policy") or {}).get("terms_and_conditions", "ask"))
    if not pol.startswith("preauthorized") or not is_consent_question(text):
        return None
    opt = None
    if options:
        aff = [o for o in options if AFFIRM_OPT_RX.match(norm(str(o))) and not NEG_RX.search(norm(str(o)))]
        if len(aff) != 1:
            return None
        opt = aff[0]
    return {"question": text, "question_id": "consent_policy", "status": STATUS_OK, "answer": "Yes", "option": opt,
            "confidence": 0.9, "source": "consent_policy", "consent": True, "tick": True,
            "note": "Ticked under her standing consent (profile consent_policy.terms_and_conditions); list it in the report."}


def is_essay_question(text):
    t = norm(text)
    return len(t) > 15 and bool(ESSAY_RX.search(t))


def _fallback_entry(ws, question_text, options=None):
    """Claude-written bank entry (FALLBACK_SOURCES) for this label, or None."""
    t = norm(question_text)
    canon = match_question(question_text)
    if canon and canon.get("category") in NO_FALLBACK_CATEGORIES:
        return None
    co = company_words(CONTEXT.get("company"))
    for a in reversed(load_answers(ws).get("answers", [])):
        if a.get("source") in FALLBACK_SOURCES and a.get("patterns") and a.get("answer") not in (None, "") \
                and _match_any(a["patterns"], t) and _entry_usable(a, question_text, options):
            if canon and canon.get("type") == "per_job_essay" and not a.get("company"):
                # "Why do you want to work here?" was written for one employer: reuse it only for that employer
                said = set(re.findall(r"[a-z0-9&]+", " ".join([str(a.get("note") or ""), str(a.get("example") or "")] + a["patterns"]).lower()))
                if not co or co[0] not in said:
                    continue
            return a
    return None


def match_question(text):
    """Return the first canonical question whose patterns match the normalized label (or None)."""
    t = norm(text)
    bank = _bank()
    ctx = bank.get("work_auth_context")
    for q in bank["questions"]:
        if _match_any(q["patterns"], t):
            # single words ("unrestricted", "any employer") are work-authorization questions only in a work-auth
            # context: "minimum age requirement for unrestricted employment" / "terminated by any employer" are not
            if q.get("requires_context") and ctx and not (re.search(ctx, t, re.I) or re.search(ctx, pnorm(t), re.I)):
                continue
            return q
    return None


def has_work_auth_context(text):
    ctx = _bank().get("work_auth_context")
    return bool(ctx and re.search(ctx, norm(text), re.I))


# ---------------------------------------------------------------- options
def _num(s):
    m = re.findall(r"\$?\s*(\d[\d,]*)(\s*k)?", s or "", re.I)
    out = []
    for n, k in m:
        v = int(n.replace(",", ""))
        if k:
            v *= 1000
        out.append(v)
    return out


# polarity: an option asserting the opposite of the answer must never win
POS_START_RX = re.compile(r"^(yes\b|(i )?identify as\b|i am an? |i have an? |i do have\b|i am (hispanic|latino|latina|latinx)\b)")
NEG_START_RX = re.compile(r"^(no\b|not\b|never\b|none\b|i (am|do|have|will|did) (not|never)\b|i (don't|haven't|won't|didn't)\b)")
DEGREE_FAMILIES = (("bachelor", "bachelor"), ("master", "master"), ("associate", "associate"), ("doctor", r"doctor|phd|ph d"), ("mba", "mba"))
DEGREE_FILLER = set("of in the degree degrees s and a an".split())


def _polarity(text):
    """-1 for a 'no / not a veteran' style answer, +1 for 'yes / I identify as ...', 0 neutral/decline."""
    n = norm(text)
    if not n or DECLINE_RX.search(n):
        return 0
    if NEG_START_RX.match(n):
        return -1
    if POS_START_RX.match(n):
        return 1
    return 0


NONVET_RX = re.compile(r"^(\d+ ?[-.)] ?)?((no,? )?(i am |i'm )?not a (protected )?veteran|no military service|(no,? )?i have not served|(no,? )?i did not serve|(no,? )?i do not identify as a (protected )?veteran|(i am )?not a veteran)")


def _conflicts(option, pol, veteran=False):
    """True when `option` asserts the opposite of an answer with polarity `pol`.
    veteran=True: the answer is a not-a-veteran answer, so every option that asserts ANY veteran status conflicts
    ("Veteran, just not protected", "I am a veteran, but not a protected veteran"; Dec 2026)."""
    n = norm(option)
    if pol < 0 and veteran and re.search(r"\bveteran", n) and not NONVET_RX.search(n) and not DECLINE_RX.search(n):
        return True
    if pol < 0:
        # "Veteran but Not a Protected Veteran" / "Protected Veteran" assert veteran status even though they contain
        # "not a protected veteran" (Danaher 2026-11-09 picked it for a non-veteran)
        return bool(POS_START_RX.match(n)) or bool(re.match(r"(protected |disabled |armed forces |recently separated )?veteran\b", n))
    if pol > 0:
        return bool(NEG_START_RX.match(n)) or bool(DECLINE_RX.search(n))
    return False


def _degree_words(text):
    fam = "|".join(rx for _, rx in DEGREE_FAMILIES)
    t = re.sub(fam, " ", pnorm(text))
    return {w for w in t.split() if w not in DEGREE_FILLER}


def _degree_pick(answer, opts):
    """Map 'Bachelor of Engineering' onto the offered degree list: same field > generic "Bachelor's Degree" >
    Science. Never Arts (or another unrelated field) unless the answer itself says so. Returns (option|None, how|None)."""
    na = pnorm(answer)
    for name, rx in DEGREE_FAMILIES:
        if re.search(rx, na):
            break
    else:
        return None, None
    fam = [o for o in opts if re.search(rx, pnorm(o))]
    if not fam:
        return None, None
    want = _degree_words(answer)
    if want:
        scored = [(len(want & _degree_words(o)), o) for o in fam]
        best = max(sc for sc, _ in scored)
        if best:
            top = [o for sc, o in scored if sc == best]
            return sorted(top, key=len)[0], "degree-field"
    generic = [o for o in fam if not _degree_words(o)]
    if generic:
        return sorted(generic, key=len)[0], "degree-generic"
    sci = [o for o in fam if "science" in pnorm(o)]
    if sci and not re.search(r"\barts?\b", na):
        return sorted(sci, key=len)[0], "degree-science"
    return None, "degree-no-safe-match"


RELOC_YES_RX = re.compile(r"relocat|\bmove\b|moving|open to (re)?locat")
RELOC_NO_RX = re.compile(r"\b(not|unwilling|unable|cannot|can't|won't|no longer)\b[^,;.]{0,25}\b(relocat|move|moving|open)|remote only|\bno,? and\b|\bnot open\b")
SOURCE_TIERS = (
    re.compile(r"company('?s)? (web ?site|site|careers?|page)|careers? (page|site|web ?site|portal)|corporate (web ?)?site|our (web ?)?site"
               r"|(employer|company) (web ?site|site)|career (page|site|web ?site)|direct(ly)? (on|from|through|via) (the )?(company|website)"),
    re.compile(r"\bweb ?site\b|\binternet\b|\bonline\b|\bweb\b"),
    re.compile(r"^other\b"),
)
SOURCE_BAD_RX = re.compile(r"job (board|site|search)|indeed|linkedin|glassdoor|social|campus|university|college|internal|employee|referr|recruiter|agency|event|fair|search engine|google")


def semantic_pick(answer, opts):
    """Meaning-based fallback when no wording matches (Givebutter 2026-12-27):
    'No, but willing to relocate' -> the not-local-but-willing option ('No - open to relocating');
    'Company careers website' -> 'Company website' / 'Careers page', then a generic website option, then 'Other'.
    -> (option|None, reason)."""
    na = norm(answer)
    if RELOC_YES_RX.search(na) and not RELOC_NO_RX.search(na):
        c = [o for o in opts if RELOC_YES_RX.search(norm(o)) and not RELOC_NO_RX.search(norm(o)) and not DECLINE_RX.search(norm(o))]
        lead = re.match(r"(yes|no)\b", na)
        if lead and len(c) > 1:
            c = [o for o in c if norm(o).startswith(lead.group(1))] or c
        if len(c) == 1:
            return c[0], "willing to relocate"
    if _canon(na) == "company careers website":
        for i, rx in enumerate(SOURCE_TIERS):
            c = [o for o in opts if rx.search(norm(o)) and (i == 2 or not SOURCE_BAD_RX.search(norm(o)))]
            if c:
                return sorted(c, key=len)[0], ("company site", "website", "other (no company-site option)")[i]
    return None, None


def choose_option(answer, options, hints=None, strategy=""):
    """Pick the option that matches `answer`. Returns (option|None, how)."""
    if not options:
        return None, "no-options"
    opts = [o for o in options if norm(o) not in ("", "select one", "select...", "--")]
    na = norm(str(answer))
    # 1. bracket dropdowns (salary)
    if strategy == "bracket":
        vals = _num(str(answer))
        if vals:
            v = vals[0]
            ranges = []
            for o in opts:
                ns = _num(o)
                if len(ns) >= 2:
                    ranges.append((ns[0], ns[1], o))
                elif len(ns) == 1 and re.search(r"greater|more than|over|\+", o, re.I):
                    ranges.append((ns[0], 10**9, o))
            for lo, hi, o in ranges:
                if lo == v:
                    return o, "bracket-start"
            for lo, hi, o in ranges:
                if lo <= v < hi:
                    return o, "bracket-contains"
    # 2. exact / normalized-equal
    for o in opts:
        if norm(o) == na:
            return o, "exact"
    for o in opts:
        if pnorm(o) == pnorm(str(answer)) and pnorm(o):
            return o, "exact-normalized"
    # never consider an option that asserts the opposite of the answer (identify AS a veteran vs not a veteran)
    pol = _polarity(str(answer))
    vet = bool(re.search(r"veteran|military|\bserved?\b", na))
    opts = [o for o in opts if not _conflicts(o, pol, vet)] if pol else opts
    # 2b. options that START with the answer (unique only)
    if na:
        starts = [o for o in opts if re.match(re.escape(na) + r"(\W|$)", norm(o))]
        if len(starts) == 1:
            return starts[0], "starts-with"
    # 2c. degree mapping
    dopt, dhow = _degree_pick(str(answer), opts)
    if dopt:
        return dopt, dhow
    if dhow == "degree-no-safe-match":
        return None, dhow
    # 3. hints, most specific first
    for h in hints or []:
        hits = [o for o in opts if re.search(h, norm(o), re.I)]
        if len(hits) == 1:
            return hits[0], f"hint:{h}"
        if len(hits) > 1:
            # prefer one that also contains the stored answer text, else the shortest
            both = [o for o in hits if na and na in norm(o)]
            if len(both) == 1:
                return both[0], f"hint+answer:{h}"
            starts = [o for o in hits if norm(o).startswith(na)] if na else []
            if len(starts) == 1:
                return starts[0], f"hint+start:{h}"
            return sorted(hits, key=len)[0], f"hint-multi:{h}"
    # 3b. a long Yes/No answer ("Yes - I will require sponsorship now and in the future") on a plain Yes/No list
    lead = re.match(r"(yes|no)\b", na)
    if lead and na not in ("yes", "no") and not any(norm(o).startswith(na) for o in opts):
        plain = [o for o in opts if norm(o) == lead[1]]
        if len(plain) == 1:
            return plain[0], "lead-polarity"
    # 4. yes / no polarity
    bank = _bank()
    if na in ("yes", "no"):
        rx = bank.get("yes_hints" if na == "yes" else "no_hints", [])
        cands = []
        for o in opts:
            no_ = norm(o)
            if DECLINE_RX.search(no_):
                continue
            if any(re.search(r, no_) for r in rx):
                if na == "yes" and NEG_RX.search(no_) and not no_.startswith("yes"):
                    continue
                cands.append(o)
        if len(cands) == 1:
            return cands[0], "polarity"
        if len(cands) > 1:
            starts = [o for o in cands if norm(o).startswith(na)]
            if len(starts) == 1:
                return starts[0], "polarity-start"
    # 5. answer as a whole word inside exactly one option (never a silent first partial match)
    if na:
        hits = [o for o in opts if re.search(r"(^|\W)" + re.escape(na) + r"($|\W)", norm(o))]
        if len(hits) == 1:
            return hits[0], "contains"
        if len(hits) > 1:
            return None, "ambiguous:" + " | ".join(hits)
        # option text inside the answer (answer is more detailed than the option)
        inside = [o for o in opts if len(norm(o)) > 3 and norm(o) in na]
        if len(inside) == 1:
            return inside[0], "option-in-answer"
    sem, why = semantic_pick(str(answer), opts)
    if sem:
        return sem, "semantic:" + why
    if pol < 0:  # 'No ...' answer: a single negatively-phrased option ("Not Hispanic or Latino", "I am not ...")
        negs = [o for o in opts if NEG_START_RX.match(norm(o)) and not DECLINE_RX.search(norm(o))]
        if RELOC_YES_RX.search(na) and not RELOC_NO_RX.search(na):  # 'No, but willing to relocate' is not 'No - remote only'
            negs = [o for o in negs if not RELOC_NO_RX.search(norm(o))]
        if len(negs) == 1:
            return negs[0], "negative-option"
    return None, "no-match"


# ---------------------------------------------------------------- lookup
def _skill_years(ws, text, prof):
    m = re.search(r"(with|in|using|of) ([a-z0-9 .#+/-]{2,40})", norm(text))
    if not m:
        return None
    skill = re.sub(r"\b(experience|do you have|years?|total|professional|relevant|overall|work|of|the|in|industry)\b", "", m.group(2)).strip(" ?.")
    if len(skill) < 2:  # "Years of experience": no skill named ("" matched every key and gave a skill's years)
        return None
    exp = prof.get("experience", {}) or {}
    table = dict(exp.get("skill_years", {}) or {})
    for k, v in exp.items():
        if k.startswith("years_") and v not in (None, ""):
            table.setdefault(k[6:], v)
    for k, v in table.items():
        if k.lower() and (k.lower() in skill or skill in k.lower()):
            return v
    return None


# ---------------------------------------------------------------- location fields / location questions
# A typeahead/location FIELD wants a place, never Yes/No ("Yes" typed into a location box became "Yessentuki, Russia").
LOCATION_FIELD_RX = re.compile(
    r"^(your |current |home |candidate |present )?(location|city|city of residence|location \(city\)|city,? state|city and state"
    r"|city/state|location \(city, state\)|current city|current location)$"
    r"|^where (are you|do you) (currently )?(located|based|live|reside)\b(?!.{0,20}\b(in|near|within)\b)")
# A Yes/No question about living in a named place: answered from the profile city/state, not from a learned pattern
LOC_Q_RX = re.compile(
    r"^(are you|do you|will you be|is your (home|residence|primary residence))\b[^?]{0,30}?\b(currently )?"
    r"(located|based|living|residing|live|reside|situated)\s+(in|near|within|around|close to|inside)\s+(?P<place>[^?]+)")
US_STATES = {"alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca", "colorado": "co",
             "connecticut": "ct", "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
             "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
             "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
             "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
             "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny", "north carolina": "nc",
             "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
             "rhode island": "ri", "south carolina": "sc", "south dakota": "sd", "tennessee": "tn", "texas": "tx",
             "utah": "ut", "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
             "wisconsin": "wi", "wyoming": "wy", "district of columbia": "dc"}
OTHER_PLACES_RX = re.compile(
    r"\b(nyc|new york|manhattan|brooklyn|san francisco|bay area|silicon valley|seattle|chicago|boston|los angeles|\bla\b metro"
    r"|austin|atlanta|dallas|houston|miami|washington,? d\.?c|\bdc\b|philadelphia|phoenix|san diego|san jose|portland"
    r"|minneapolis|detroit|charlotte|raleigh|nashville|pittsburgh|toronto|vancouver|montreal|london|dublin|berlin"
    r"|amsterdam|paris|bangalore|bengaluru|hyderabad|india|canada|mexico|europe|uk|united kingdom)\b")


def is_location_field(text):
    return bool(LOCATION_FIELD_RX.search(norm(text).rstrip("?:. ").strip()))


def _profile_place(prof):
    pers = prof.get("personal", {}) or {}
    state = norm(str(pers.get("state") or ""))
    code = norm(str(pers.get("state_code") or US_STATES.get(state, "")))
    return {"city": norm(str(pers.get("city") or "")), "state": state, "code": code,
            "county": norm(str(pers.get("county") or "")).replace(" county", ""),
            "metro": [norm(str(m)) for m in (pers.get("metro_area") if isinstance(pers.get("metro_area"), list)
                                              else [pers.get("metro_area")]) if m],
            "country": norm(str(pers.get("country") or ""))}


def location_question_answer(prof, text):
    """'Are you located in the NYC area?' -> 'No' for a Colorado profile; 'Yes' when the place names her city, state,
    county or metro; None when the place cannot be decided from the profile (an office list, an unknown place)."""
    t = norm(text)
    if re.search(r"relocat|commut|willing|able to|open to|office|hub|one of|listed|following|this (role|position|job)", t):
        return None
    m = LOC_Q_RX.search(t)
    if not m:
        return None
    place = " " + re.sub(r"[^a-z0-9 ]+", " ", m.group("place")) + " "
    me = _profile_place(prof)
    word = lambda w: bool(w) and re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", place)
    if not me["state"] and not me["city"]:
        return None
    if word(me["state"]) or (len(me["code"]) == 2 and re.search(r"(?<![a-z])" + me["code"] + r" (area|metro|region)?\s*$", place)):
        return "Yes"
    if any(word(s) for s in US_STATES if s != me["state"]):
        return "No"
    if word(me["city"]) or word(me["county"]) or any(word(x) for x in me["metro"]):
        return "Yes"
    if re.fullmatch(r"\s*(the )?(us|u s|usa|united states( of america)?)( area)?\s*", place) and me["country"] in ("", "us", "usa", "united states", "united states of america"):
        return "Yes"
    if OTHER_PLACES_RX.search(place):
        return "No"
    return None


# ---------------------------------------------------------------- work-authorization multiple choice by meaning
SPON_RX = re.compile(r"sponsor|\bvisa\b|h-?1b|\brenew|\btransfer|work permit")
SPON_NEG_RX = re.compile(r"\b(not|no|without|never|don't|do not|doesn't|does not|won't|will not)\b[^.;]{0,40}\b(requir|need|sponsor)"
                         r"|\bno (visa )?sponsorship|\bnot (currently )?(legally )?authori[sz]ed|\bunable to work|\bnot eligible")
CITIZEN_OPT_RX = re.compile(r"\bcitizen|permanent resident|green card|lawful permanent|\blpr\b|asylee|refugee")


def work_auth_pick(prof, label, options):
    """Pick a multiple-choice work-authorization option by meaning (Intercom picked "citizen, permanent resident ...").
    Only for statement lists (no option starts with Yes/No). Returns (option|None, reason) or (None, None) when the
    rule does not apply."""
    opts = [o for o in (options or []) if norm(o) and not PLACEHOLDER_RX.match(norm(o))]
    if len(opts) < 1 or any(re.match(r"(yes|no)\b", norm(o)) for o in opts):
        return None, None
    if not any(SPON_RX.search(norm(o)) or CITIZEN_OPT_RX.search(norm(o)) for o in opts):
        return None, None
    if not (has_work_auth_context(label) or any(SPON_RX.search(norm(o)) for o in opts)):
        return None, None
    wa = prof.get("work_authorization", {}) or {}
    need = norm(str(wa.get("requires_sponsorship_now_or_future") or "")).startswith("yes")
    citizen = norm(str(wa.get("us_citizen") or "")).startswith("yes")
    if not need or citizen:
        return None, None  # the plain bank answer is right for people who need no sponsorship
    spon = [o for o in opts if SPON_RX.search(norm(o)) and not SPON_NEG_RX.search(norm(o)) and not CITIZEN_OPT_RX.search(norm(o))]
    if not spon:
        return None, "no option says sponsorship is required"
    if len(spon) == 1:
        return spon[0], "work-auth: requires sponsorship"
    rank = lambda o: (0 if re.search(r"h-?1b|transfer", norm(o)) or (re.search(r"\bnow\b|current", norm(o)) and "future" in norm(o))
                      else 1 if re.search(r"\bnow\b|currently|immediate", norm(o)) else 2)
    best = min(rank(o) for o in spon)
    top = [o for o in spon if rank(o) == best]
    return (top[0], "work-auth: requires sponsorship (ranked)") if len(top) == 1 else (None, "ambiguous:" + " | ".join(top))


# ---------------------------------------------------------------- salary floor from the posting
def posted_salary_min(job):
    """Lowest annual amount the posting states (job.json 'salary' / 'salary_text': '$155,000-$185,000', '$150k - $190k').
    Hourly ranges and missing values -> None."""
    for key in ("salary", "salary_text"):
        s = str((job or {}).get(key) or "")
        if not s.strip():
            continue
        if re.search(r"/\s*h(ou)?r\b|per hour|hourly|an hour", s, re.I):
            continue
        vals = []
        for n, k in re.findall(r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kK])?\b", s):
            try:
                v = float(n.replace(",", "")) * (1000 if k else 1)
            except ValueError:
                continue
            if 20000 <= v <= 2000000:
                vals.append(int(v))
        if vals:
            return min(vals[:2])
    return None


def apply_salary_floor(res, floor, options=None, label=""):
    """Desired-salary answer = max(stored answer, posting minimum): never ask for less than the posting's own floor
    (the runner typed 140000 into postings whose range starts at 155k). Bracket lists get the bracket holding it."""
    if not floor or res.get("status") != STATUS_OK:
        return res
    if res.get("question_id") != "desired_salary" and not (label and (match_question(label) or {}).get("id") == "desired_salary"):
        return res
    ans = str(res.get("answer") or "")
    m = re.search(r"(\d[\d,]*)(\s*k)?", ans, re.I)
    if not m:
        return res
    base = int(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
    if base >= floor:
        return res
    tok = (f"{floor // 1000}k" if m.group(2) else f"{floor:,}" if "," in m.group(1) else str(floor))
    new = ans[:m.start()] + tok + ans[m.end():]
    res = dict(res, answer=new, salary_floor=floor,
               note=(res.get("note") or "") + f" [raised to the posting's minimum {floor:,} (stored {base:,})]")
    if options:
        opt, how = choose_option(new, options, None, "bracket")
        res.update(option=opt, option_match=how)
        if opt is None:
            res.update(status=ASK, confidence=0.3)
    return res


# ---------------------------------------------------------------- dates
def start_date(days=14, fmt="%m/%d/%Y", today_=None):
    """Earliest start date = today + notice period, in the form's format."""
    from datetime import timedelta
    return ((today_ or date.today()) + timedelta(days=days)).strftime(fmt)


def _fresh_date(answer, days=14):
    """A stored full date that is already too close / past ('12/17/2026' recorded in November) -> today + days, same format."""
    from datetime import datetime as _dt
    s = str(answer or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y", "%d/%m/%Y"):
        try:
            d = _dt.strptime(s, fmt).date()
        except ValueError:
            continue
        floor = date.fromordinal(date.today().toordinal() + days)
        return start_date(days, fmt) if d < floor else None
    return None


# ---------------------------------------------------------------- free text never gets a bare Yes/No
YESNO_Q_RX = re.compile(r"^(are|do|does|did|have|has|had|will|would|can|could|is|was|were|should|may|might|shall|if|please confirm|confirm)\b"
                        r"|\byes or no\b|\(y/n\)|\byes/no\b")
FREE_TEXT_TOPICS = (
    ("referral", re.compile(r"\brefer(red|ral|rer|ring)\b|\breferred by\b")),
    ("country", re.compile(r"\bcountry\b|\bnation\b")),
    ("metro", re.compile(r"\bmetro(politan)?\b|nearest (major )?(city|metro|hub)|closest (major )?(city|metro)")),
    ("city", re.compile(r"\bcity\b|\btown\b|where .{0,20}(located|based|live|reside)|\blocation\b")),
    ("years", re.compile(r"\byears?\b.{0,30}\bexperience\b|how many years|\byrs\b")),
)


def free_text_answer(ws, prof, label):
    """What a free-text / typeahead field asking for a place or a number gets instead of Yes/No.
    -> (answer|None, source). city -> 'City, State'; metro -> personal.metro_area (none set -> ask);
    country -> personal.country; years -> experience years from the profile / master resume."""
    t = norm(label)
    pers = prof.get("personal", {}) or {}
    for topic, rx in FREE_TEXT_TOPICS:
        if not rx.search(t):
            continue
        if topic == "country":
            return (str(pers.get("country") or "United States"), "profile:personal.country")
        if topic == "metro":
            m = pers.get("metro_area")
            m = m[0] if isinstance(m, list) and m else m
            if m:
                return str(m), "profile:personal.metro_area"
            return None, None  # a suburb is not a metro: set personal.metro_area (e.g. "Denver, CO") in profile.json
        if topic == "city":
            alt = _lookup_main(ws, "Current location")
            if alt.get("status") == STATUS_OK and not re.match(r"(yes|no)\b", norm(str(alt.get("answer") or ""))):
                return str(alt["answer"]), alt.get("source") or "answer bank: current_location"
            return (", ".join(x for x in (pers.get("city"), pers.get("state")) if x) or None, "profile:personal.city/state")
        if topic == "referral":
            ref = norm(str((prof.get("standard_answers", {}) or {}).get("referred_by_employee") or ""))
            return ("N/A", "profile:standard_answers.referred_by_employee") if ref.startswith("no") else (None, None)
        if topic == "years":
            y = _skill_years(ws, label, prof)
            if y in (None, ""):
                y = total_years(ws)  # from the earliest start date in the master resume
            if y in (None, ""):
                exp = prof.get("experience", {}) or {}
                y = exp.get("years_total")
            if y in (None, ""):
                y = ((ws.master() or {}).get("facts") or {}).get("years_experience")
            m = re.search(r"\d+(\.\d+)?", str(y or ""))
            return (m.group(0) if m else None, "profile:experience years")
    return None, None


FULL_ADDRESS_RX = re.compile(r"\baddress\b")
# "how we should address you" / "address a conflict" / pronouns: the verb, never a postal address (Thyme Care 2026-12-27)
ADDRESS_VERB_RX = re.compile(r"pronoun|\baddress(ed|ing)?\s+(you|him|her|them|me|a|an|the|this|these|those|issues?|challenges?|problems?|conflicts?|concerns?|gaps?)\b"
                             r"|\b(to|should|would|we|they|i|you|be) address(ed)?\b|\bhow (to |we |should |would |do )?\w* ?address\b|\bbe addressed\b")
ADDRESS_PART_RX = re.compile(r"e-?mail|\bweb|url|\bip\b|line ?[12]|street|apartment|\bapt\b|suite|unit|ship|billing|mailing address line"
                             r"|work address|employer|company|school|previous|prior|former|^(do|does|did|is|are|have|has|will|would|can)\b")


def full_address(prof):
    """'12 Main St, Lakewood, Colorado 80226' from profile.personal (None when no street)."""
    p = prof.get("personal", {}) or {}
    if not p.get("address_line1"):
        return None
    tail = " ".join(x for x in (str(p.get("state") or ""), str(p.get("zip") or "")) if x)
    return ", ".join(x for x in (str(p["address_line1"]), str(p.get("city") or ""), tail) if x)


# ---------------------------------------------------------------- work authorization for a country other than the US
OTHER_COUNTRIES = ("canada", "mexico", "united kingdom", "uk", "england", "great britain", "britain", "ireland", "india",
                   "germany", "france", "netherlands", "spain", "portugal", "poland", "italy", "sweden", "switzerland",
                   "australia", "new zealand", "singapore", "japan", "china", "hong kong", "israel", "brazil", "argentina",
                   "costa rica", "colombia", "philippines", "romania", "czech republic", "european union", "eu",
                   "united arab emirates", "uae", "south africa", "korea", "taiwan", "malaysia")
US_RX = re.compile(r"\bunited states\b|\bu\.s\.(a\.)?|\busa\b|\b(in|the|within) (the )?us\b|\bus (citizen|work|based|person|employer)|\bamerica\b")


def foreign_country(text):
    """The non-US country a work-authorization question is about ('authorized to work in Canada'), else None."""
    t = norm(text)
    hits = [c for c in OTHER_COUNTRIES if re.search(r"(?<![a-z])" + re.escape(c) + r"(?![a-z])", t)]
    if not hits or US_RX.search(t):
        return None
    return hits[0]


def foreign_auth_answer(prof, text):
    """'Are you authorized to work in Canada?' is not the US question: Yes only for her citizenship country;
    'require sponsorship to work in Canada?' -> Yes unless it is her citizenship country. None when not applicable."""
    country = foreign_country(text)
    if not country or not has_work_auth_context(text):
        return None
    t = norm(text)
    cit = norm(str((prof.get("work_authorization", {}) or {}).get("citizenship") or ""))
    home = bool(cit) and (country in cit or cit in country)
    if re.search(r"sponsor|visa|work permit", t):
        return "No" if home else "Yes"
    if re.search(r"authori[sz]ed|eligible|legally|right to work|permitted to work", t):
        return "Yes" if home else "No"
    return None


def lookup(ws, question_text, options=None):
    res = _lookup_policy(ws, question_text, options)
    ans = norm(str(res.get("answer") or ""))
    if res.get("status") == STATUS_OK and not options and (res.get("source") == "consent_policy" or (
            (is_consent_question(question_text) or res.get("question_id") in _tick_ids())
            and AFFIRM_OPT_RX.match(ans) and not NEG_RX.search(ans))):
        # a consent / acknowledgement checkbox answered "I acknowledge", "I agree", "Acknowledge/Confirm": tick it
        res = {**res, "tick": True}
    return res


def _lookup_policy(ws, question_text, options=None):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    res = _lookup_core(ws, question_text, options)
    if res.get("status") in (ASK, TICK, AMBIG) or (res.get("status") == STATUS_OK and options and not res.get("option")
                                                    and is_consent_question(question_text)):
        ca = consent_answer(ws.profile() or {}, question_text, options)
        if ca:
            return ca
    if res.get("status") in (ASK, ESSAY):
        a = _fallback_entry(ws, question_text, options)
        if a:
            alt = {**res, "question_id": a.get("id") or res.get("question_id"), "answer": a["answer"], "source": a["source"],
                   "confidence": 0.8, "status": STATUS_OK, "note": (a.get("note") or "") + f" [{a['source']} entry]"}
            alt = _with_option(alt, options, a.get("options_hint"), "")
            if alt.get("status") == STATUS_OK and (not options or alt.get("option")):
                return alt
    if res.get("status") == ASK and not options and is_essay_question(question_text):
        res = {**res, "status": ESSAY, "note": "Essay question: write a truthful, job-specific answer from master_resume.json, "
                                                "record it (source claude_from_master, company=<employer>), then run apply again."}
    return res


def _lookup_core(ws, question_text, options=None):
    """Best answer for a question label (see _lookup_main), then meaning-based corrections:
    location fields never get Yes/No, Yes/No location questions come from the profile city/state, work-authorization
    statement lists are picked by meaning, and stale stored start dates move to today + 14 days."""
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    prof = ws.profile() or {}
    text = str(question_text or "")
    same_q = lambda: [a for a in load_answers(ws).get("answers", []) if a.get("source") in ("user_correction", "user_filled")
                      and pnorm(a.get("example", "")) == pnorm(text)]
    # an "Address" text box gets the whole address, not one part (Greenhouse got the ZIP only)
    if not options and FULL_ADDRESS_RX.search(norm(text)) and not ADDRESS_PART_RX.search(norm(text)) and not ADDRESS_VERB_RX.search(norm(text)) and not same_q():
        full = full_address(prof)
        if full:
            return {"question": question_text, "question_id": "address_full", "status": STATUS_OK, "answer": full, "option": None,
                    "confidence": 0.9, "source": "profile:personal (street, city, state, zip)", "note": "full address"}
    # work authorization for ANOTHER country ("authorized to work in Canada?") never gets the US answer
    fa = foreign_auth_answer(prof, text)
    if fa and not same_q():
        res = {"question": question_text, "question_id": "work_auth_other_country", "status": STATUS_OK, "answer": fa,
               "option": None, "confidence": 0.85, "source": "profile:work_authorization.citizenship",
               "note": f"question is about {foreign_country(text)}, not the US: answered from citizenship"}
        return _with_option(res, options, None, "")
    # Yes/No "are you located in <place>?": the profile decides, unless the user answered this very question
    loc = location_question_answer(prof, text)
    if loc:
        same = [a for a in load_answers(ws).get("answers", []) if a.get("source") in ("user_correction", "user_filled")
                and pnorm(a.get("example", "")) == pnorm(text)]
        if not same:
            res = {"question": question_text, "question_id": "location_question", "status": STATUS_OK, "answer": loc,
                   "option": None, "confidence": 0.9, "source": "profile:personal.city/state",
                   "note": "answered from the profile city/state"}
            return _with_option(res, options, None, "")
    res = _lookup_main(ws, question_text, options)
    # a location / typeahead field wants a place, never Yes/No
    if is_location_field(text) and re.fullmatch(r"(yes|no)\b.*", norm(str(res.get("answer") or ""))) and res.get("status") == STATUS_OK:
        alt = _lookup_main(ws, "Current location", options)
        if alt.get("status") == STATUS_OK and not re.match(r"(yes|no)\b", norm(str(alt.get("answer") or ""))):
            alt.update(question=question_text, note=(alt.get("note") or "") + " [location field: place, not Yes/No]")
            res = alt
        else:
            pers = prof.get("personal", {}) or {}
            place = ", ".join(x for x in (pers.get("city"), pers.get("state")) if x)
            res = {"question": question_text, "question_id": "current_location", "status": STATUS_OK if place else ASK,
                   "answer": place or None, "option": None, "confidence": 0.8, "source": "profile:personal.city/state",
                   "note": "location field: place, not Yes/No"}
            res = _with_option(res, options, None, "") if place else res
    # work-authorization statement lists: pick by meaning (never "citizen / permanent resident" for a visa holder)
    if options and has_work_auth_context(text) or (options and any(SPON_RX.search(norm(str(o))) for o in options)):
        keep = res.get("source") in ("user_correction", "user_filled") and str(res.get("option_match", "")).startswith("exact")
        if not keep:
            opt, why = work_auth_pick(prof, text, options)
            if opt:
                res.update(status=STATUS_OK, option=opt, answer=res.get("answer") or opt, option_match=why, confidence=0.9,
                           question_id=res.get("question_id") or "work_auth_choice", source=res.get("source") or "profile:work_authorization",
                           note=(res.get("note") or "") + " [work-auth option chosen by meaning: requires sponsorship]")
            elif why is not None and res.get("option") and CITIZEN_OPT_RX.search(norm(res["option"])):
                res.update(status=ASK, option=None, confidence=0.2,
                           note=(res.get("note") or "") + f" | '{res['option'][:60]}' says citizen/permanent resident - not true; ask the user ({why})")
    # a free-text / typeahead field (no options) asking for a place or a number never gets a bare Yes/No
    if not options and res.get("status") == STATUS_OK and norm(str(res.get("answer") or "")) in ("yes", "no") \
            and not YESNO_Q_RX.search(norm(text)):
        ans, src = free_text_answer(ws, prof, text)
        if ans:
            res = {**res, "answer": ans, "option": None, "source": src, "question_id": res.get("question_id"),
                   "note": (res.get("note") or "") + " [free-text field: value, not Yes/No]"}
        elif re.match(r"(what|which|where|how|when|who|name|list|enter|provide|specify)\b", norm(text)) or any(rx.search(norm(text)) for _, rx in FREE_TEXT_TOPICS):
            res = {**res, "status": ASK, "answer": None, "confidence": 0.2,
                   "note": (res.get("note") or "") + " | free-text field would get a bare Yes/No - ask the user"}
    # total years of experience: computed from the earliest start date in the master resume (the stored profile number
    # goes stale: 6 was typed in Dec 2026 for a Jun 2018 start), unless the user answered it herself
    if res.get("question_id") == "years_total" and res.get("source") not in ("user_correction", "user_filled"):
        ty = total_years(ws)
        if ty is not None:
            res = {**res, "status": STATUS_OK, "answer": str(ty), "source": "master_resume: earliest start date", "confidence": 0.9}
            res = _with_option(res, options, None, "") if options else res
    # an unanswered free-text field asking for a place or a number: the profile has it
    if not options and res.get("status") == ASK and not YESNO_Q_RX.search(norm(text)) and len(norm(text)) < 80 \
            and not is_ai_agent_question(text):
        ans, src = free_text_answer(ws, prof, text)
        if ans:
            res = {**res, "status": STATUS_OK, "answer": ans, "source": src, "confidence": 0.8,
                   "question_id": res.get("question_id") or "free_text_profile", "note": "free-text field filled from the profile"}
    # sponsorship: a stored affirmative variant ("Yes, now") on a list with exactly one affirmative option
    if options and str(res.get("question_id") or "").startswith("sponsor") and res.get("status") in (ASK, AMBIG) \
            and res.get("answer") and re.match(r"(yes|no)\b", norm(str(res["answer"]))):
        want_yes = _yes_variant(res["answer"])
        c = [o for o in options if (_yes_variant(o) if want_yes else re.match(r"no\b", norm(str(o))))]
        if len(c) == 1:
            res = {**res, "status": STATUS_OK, "option": c[0], "option_match": "sponsorship-polarity", "confidence": 0.85}
    # a stored start date that is already past / too close
    if res.get("status") == STATUS_OK and res.get("question_id") == "start_date" and not options:
        fresh = _fresh_date(res.get("answer"))
        if fresh:
            res.update(answer=fresh, note=(res.get("note") or "") + " [stored date was too close: today + 14 days]")
    return res


def _lookup_main(ws, question_text, options=None):
    """Best answer for a question label. Returns a dict with status/answer/option/confidence/source.
    A long label (question + explanation paragraph) that does not resolve is retried on its question sentence alone:
    words in the explanation can match an unrelated rule (Salesforce export-control question, 2026-11-16)."""
    res = _lookup_one(ws, question_text, options)
    text = str(question_text or "")
    if res.get("status") == ASK and len(text) > 160 and "?" in text:
        first = text[:text.index("?") + 1].strip()
        if 15 <= len(first) < len(text) - 20:
            alt = _lookup_one(ws, first, options)
            if alt.get("status") == STATUS_OK:
                alt["question"] = question_text
                alt["note"] = (alt.get("note") or "") + " [matched on the question sentence; explanation text ignored]"
                return alt
    # A long EEO paragraph that names several topics ("race/ethnicity and gender") is decided by its option list
    # (Comcast 2026-11-23: the race question was answered with the gender rule).
    if res.get("status") != STATUS_OK and options and len(text) > 120:
        low = " | ".join(str(o).lower() for o in options)
        kind = ("What is your race/ethnicity?" if "asian" in low and ("white" in low or "black" in low) else
                "What is your gender?" if "female" in low and "male" in low else
                "What is your veteran status?" if "veteran" in low else None)
        if kind:
            alt = _lookup_one(ws, kind, options)
            if alt.get("status") == STATUS_OK:
                alt["question"] = question_text
                alt["note"] = (alt.get("note") or "") + " [long label: topic taken from the option list]"
                return alt
    return res


MONTHS_FULL = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


def total_years(ws, today_=None):
    """Whole years since the earliest experience start date in master_resume.json ('Jun 2018 - Oct 2020' -> 8 in Dec 2026).
    None when no date can be read."""
    starts = []
    for e in ((ws.master() or {}).get("experience") or []):
        for v in (e.get("start"), e.get("start_date"), str(e.get("dates") or "").split("-")[0].split("\u2013")[0]):
            m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{4})|(\d{1,2})/(\d{4})|(\d{4})-(\d{2})", str(v or ""))
            if not m:
                continue
            if m.group(1) and m.group(1).lower() in MONTHS_FULL:
                starts.append((int(m.group(2)), MONTHS_FULL[m.group(1).lower()]))
            elif m.group(3):
                starts.append((int(m.group(4)), int(m.group(3))))
            elif m.group(5):
                starts.append((int(m.group(5)), int(m.group(6))))
            break
    if not starts:
        return None
    y, mo = min(starts)
    t = today_ or date.today()
    return (t.year - y) - (1 if t.month < mo else 0)


def _lookup_one(ws, question_text, options=None):
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    t = norm(question_text)
    bank_ws = load_answers(ws)
    prof = ws.profile() or {}
    res = {"question": question_text, "question_id": None, "status": ASK, "answer": None, "option": None,
           "confidence": 0.0, "source": None, "note": ""}
    if is_ai_agent_question(question_text):
        res.update(status=HAND, question_id="ai_agent_disclosure", note=AI_AGENT_NOTE)
        return res

    # 1. learned answers (user corrections / user-filled) win
    learned = [a for a in bank_ws.get("answers", []) if a.get("source") in TRUSTED_SOURCES and a.get("patterns")]
    canon = match_question(question_text)
    for a in reversed(learned):  # newest first
        if _match_any(a["patterns"], t) and _entry_usable(a, question_text, options):
            if canon and a.get("id") != canon["id"] and pnorm(a.get("example", "")) != pnorm(question_text) and (
                    all(re.fullmatch(r"\(\?=\.\*(\\b)?[^()]*\)", p or "") for p in a["patterns"])
                    or (a.get("example") and has_work_auth_context(question_text) and not has_work_auth_context(a["example"]))):
                # a one-word learned pattern ("located" from "Are you located in the US?") or a learned answer about
                # something else ("What country are you located in?") must not answer a canonical question with
                # another meaning ("legally authorized to work in the country where this role is located")
                continue
            q = canon or {}
            res.update(question_id=a.get("id") or q.get("id"), answer=a["answer"], source=a["source"], confidence=0.98,
                       status=TICK if a["answer"] == TICK else STATUS_OK, note=a.get("note", ""))
            hints = a.get("options_hint") or q.get("options_hint")
            out = _with_option(res, options, hints, q.get("option_strategy", ""))
            if options and canon and a.get("id") != canon["id"] and out.get("status") != STATUS_OK \
                    and not re.match(r"(yes|no)\b", norm(str(a.get("answer") or ""))):
                # a learned free-text answer ("H-1B (valid through ...)") that fits none of the options of a canonical
                # question ("unrestricted authorization?" Yes/No): let the canonical rule answer
                res = {"question": question_text, "question_id": None, "status": ASK, "answer": None, "option": None,
                       "confidence": 0.0, "source": None, "note": ""}
                continue
            return out

    q = match_question(question_text)
    if not q:
        res["note"] = "Unknown question - ask the user, then record_answer()."
        return res
    res["question_id"] = q["id"]
    if q["type"] == "user_must_tick":
        # a user-given standing answer may exist (e.g. they said 'tick certify boxes for me')
        own = next((a for a in bank_ws.get("answers", []) if a.get("id") == q["id"] and a.get("answer") not in (None, "", TICK)), None)
        if own:
            res.update(answer=own["answer"], source=own.get("source", "setup"), confidence=0.9, status=STATUS_OK, note=own.get("note", ""))
            return _with_option(res, options, own.get("options_hint"), "")
        # standing consent recorded in profile.json consent_policy (default "ask")
        if str(((prof.get("consent_policy") or {}).get("legal_attestations", "ask"))).startswith("preauthorized"):
            res.update(answer="Yes", source="consent_policy", confidence=0.9, status=STATUS_OK,
                       note="Ticked under the user's standing consent (profile consent_policy.legal_attestations); list it in the report.")
            return _with_option(res, options, None, "")
        res.update(status=TICK, note=q.get("notes", "") or "Legal attestation - the user ticks this.")
        return res
    if q["type"] == "per_job_essay":
        res.update(status=ESSAY, note="Write a truthful, job-specific answer from master_resume.json; save it in notes.md.")
        return res

    # 2. workspace answer for this id (setup)
    # Claude-written entries (inferred / claude_from_master) never answer work authorization or EEO, and rank last elsewhere
    pool = [a for a in bank_ws.get("answers", []) if a.get("id") == q["id"]
            and not (a.get("source") in FALLBACK_SOURCES and q.get("category") in NO_FALLBACK_CATEGORIES)]
    pool.sort(key=lambda a: a.get("source") in FALLBACK_SOURCES)
    owns = [a for a in pool if a.get("answer") not in (None, "")]
    own = owns[0] if owns else (pool[0] if pool else None)
    if q.get("newest_answer_wins") and len(owns) > 1:
        # one personal answer whatever the wording (transgender / sexual orientation): the user's most recent
        # answer for this topic wins over an older id-level entry ("No" from Nov, "I don't wish to answer" from Dec)
        own = max(enumerate(owns), key=lambda ia: (str(ia[1].get("date") or ""), ia[0]))[1]
    hints = (own or {}).get("options_hint") or q.get("options_hint")
    if own and own.get("answer") not in (None, ""):
        ans = own["answer"]
        res.update(answer=ans, source=own.get("source", "setup"), confidence=0.95, note=own.get("note", ""),
                   status=ASK if ans == ASK else (TICK if ans == TICK else STATUS_OK))
        return _with_option(res, options, hints, q.get("option_strategy", ""))
    # 3. profile fallback
    val = _skill_years(ws, question_text, prof) if q["id"] == "years_skill" else _dig(prof, q.get("profile_key"))
    if isinstance(val, (list, dict)):
        val = None
    if val not in (None, ""):
        res.update(answer=str(val), source="profile:" + q["profile_key"], confidence=0.75, status=STATUS_OK)
        return _with_option(res, options, hints, q.get("option_strategy", ""))
    # 4. template default (only for generic, person-independent commitments such as "can you meet these requirements?")
    if q.get("default") not in (None, ""):
        res.update(answer=str(q["default"]), source="template_default", confidence=0.8, status=STATUS_OK, note=q.get("notes", ""))
        return _with_option(res, options, hints, q.get("option_strategy", ""))
    res["note"] = f"No stored answer for '{q['id']}' - ask the user ({q['prompt']}), then record_answer()."
    return res


DISQUALIFY_RX = re.compile(
    r"withdraws? (me|my application|my candidacy)? ?from consideration|\bi do not agree\b|\bnot agreeing\b"
    r"|\bi do not (accept|consent|acknowledge)\b|\bdecline the (terms|agreement)\b")


def _with_option(res, options, hints, strategy):
    if res["status"] != STATUS_OK or not options:
        return res
    opt, how = choose_option(res["answer"], options, hints, strategy)
    res["option_match"] = how
    if opt is None:
        res["status"] = AMBIG if how.startswith("ambiguous") else ASK
        res["confidence"] = 0.3
        res["note"] = (res.get("note") or "") + f" | could not map answer '{res['answer']}' to options ({how}) - ask the user, then record_answer() with options_hint."
    elif DISQUALIFY_RX.search(norm(opt)) and not (res.get("source") == "user_correction" and (res.get("question_id") == "employer_ai_screening_consent" or equivalent(opt, str(res.get("answer") or "")))):
        # (declining the employer's AI screening is the user's own standing answer: that refusal is allowed)
        # an option that refuses the employer's terms or withdraws the application is never chosen automatically
        res["status"] = ASK
        res["confidence"] = 0.2
        res["note"] = (res.get("note") or "") + f" | matched option '{opt[:80]}' would refuse/withdraw - ask the user."
    else:
        res["option"] = opt
        res["confidence"] = round(min(res["confidence"], 0.99 if how in ("exact", "bracket-start") else 0.9), 2)
    return res


# ---------------------------------------------------------------- record
def auto_pattern(question_text):
    words = [w for w in pnorm(question_text).split() if w not in STOP and len(w) > 2]
    if len(words) < 2:
        # one remaining word ("Are you located in the US?" -> "located") would match every question containing it
        # (it answered "Are you located in the NYC area?" with Yes): anchor the whole question instead
        return "^" + re.escape(pnorm(question_text)) + "$"
    words = words[:6]
    return "".join(rf"(?=.*\b{re.escape(w)})" for w in words)


def _same_question(q, t, answer):
    """Is a recorded label really the bank question it pattern-matched? Guards against reusing an id for a
    different question (a Yes/No answer stored under a text question, or a long label that merely mentions it)."""
    yn = bool(re.match(r"^(yes|no)\b", norm(str(answer))))
    qtype = q.get("type")
    if yn and qtype not in ("yes_no", "user_must_tick", "choice", None):
        return False
    if qtype == "yes_no" and not yn:
        return False
    prompt = norm(q.get("prompt", ""))
    return not prompt or len(t) <= 3 * max(len(prompt), 20)


def record(ws, question_text, answer, source="user_correction", note="", options_hint=None, qid=None, company=None):
    """Store/overwrite an answer. Learned entries (user_correction/user_filled) override everything for matching labels."""
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    if is_ai_agent_question(question_text):
        return {"id": "ai_agent_disclosure", "stored": False, "note": AI_AGENT_NOTE}
    data = load_answers(ws)
    answers = data.setdefault("answers", [])
    q = match_question(question_text)
    t = norm(question_text)
    if q and source != "setup" and not _same_question(q, t, answer):
        q = None  # e.g. "Home Address (... postal code)" is not the ZIP question; keep a distinct id
    qid = qid or (q or {}).get("id") or "custom_" + re.sub(r"[^a-z0-9]+", "_", norm(question_text))[:40].strip("_")
    pat = auto_pattern(question_text)
    entry = None
    for a in answers:
        # reuse an existing learned entry only when it already holds the SAME answer; a different answer becomes a new
        # entry (lookup prefers the newest), so a look-alike question can never silently overwrite another answer
        if a.get("source") == source and a.get("patterns") and _match_any(a["patterns"], t) \
                and norm(str(a.get("answer", ""))) == norm(str(answer)) and (a.get("company") or None) == (company or None):
            entry = a
            break
    if entry is None and source == "setup":
        entry = next((a for a in answers if a.get("id") == qid and a.get("source") == "setup"), None)
    if entry is None:
        entry = {"id": qid, "patterns": [], "source": source}
        answers.append(entry)
    if source != "setup" and pat not in entry["patterns"]:
        entry["patterns"].append(pat)
    entry.update(answer=answer, date=date.today().isoformat(), note=note or entry.get("note", ""),
                 example=question_text[:200])
    if options_hint:
        entry["options_hint"] = options_hint
    if company:
        entry["company"] = company
    save_json(_ws_bank_path(ws), data)
    return entry


def _yes_variant(v):
    n = norm(str(v))
    return bool(re.match(r"yes\b", n)) and not re.search(r"\b(not|no|never|don't|do not|won't|will not)\b", n[3:])


# ---------------------------------------------------------------- verify
def verify_form(ws, fields):
    """fields: [{label, value, options?, required?, kind?('file'|...)}] read back from the page.
    Returns ok / mismatches / missing_required / unknown / user_must_tick / file_problems."""
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    out = {"ok": [], "mismatches": [], "missing_required": [], "unknown": [], "user_must_tick": [], "essays": [], "file_problems": [], "hand_to_user": []}
    for f in fields or []:
        label, value = f.get("label", ""), (f.get("value") or "")
        nl, nv = norm(label), norm(str(value))
        # file uploads go in the right box
        # "Document Upload" = Workday's resume slot label at FINRA (2026-11-09)
        if f.get("kind") == "file" or re.search(r"resume|\bcv\b|cover letter|attach|^(document|file)s? upload$", nl):
            if "cover letter" in nl and not re.search(r"resume|\bcv\b", nl) and re.match(r"resume", nv):
                out["file_problems"].append({"label": label, "value": value, "problem": "Resume uploaded into the Cover Letter field"})
                continue
            if re.search(r"resume|\bcv\b", nl) and "cover" not in nl and re.match(r"cover", nv):
                out["file_problems"].append({"label": label, "value": value, "problem": "Cover letter uploaded into the Resume field"})
                continue
            if f.get("required") and not nv:
                out["missing_required"].append(label)
            else:
                out["ok"].append(label)
            continue
        if f.get("required") and not nv:
            out["missing_required"].append(label)
            continue
        r = lookup(ws, label, f.get("options"))
        if r["status"] == HAND:
            out["hand_to_user"].append(label)
            continue
        if r["status"] == TICK:
            out["user_must_tick"].append(label)
            continue
        if r["status"] == ESSAY:
            out["essays"].append(label)
            continue
        if r["status"] in (ASK, AMBIG):
            if nv:
                out["unknown"].append({"label": label, "value": value, "note": r["note"]})
            continue
        expected = r.get("option") or r["answer"]
        if not nv:
            out["mismatches"].append({"label": label, "expected": expected, "found": value, "problem": "empty"})
        elif equivalent(value, expected):
            out["ok"].append(label)
        elif (re.fullmatch(r"\d+(\.\d+)?", norm(str(expected))) and nv in ("yes", "no")
              and re.search(r"(\d+)\s*(\+|or more|or greater)\s*years|at least (\d+) years", nl)):
            # "Do you have 5 or more years ...?" with a stored year count (6): Yes iff count >= threshold
            m = re.search(r"(\d+)\s*(?:\+|or more|or greater)\s*years|at least (\d+) years", nl)
            need = int(m.group(1) or m.group(2))
            (out["ok"] if (nv == "yes") == (float(expected) >= need) else out["mismatches"]).append(
                label if (nv == "yes") == (float(expected) >= need)
                else {"label": label, "expected": "Yes" if float(expected) >= need else "No", "found": value, "source": r["source"]})
        elif (any(q.get("id") == r.get("question_id") and q.get("verify_by_hint") for q in _bank().get("questions", []))
              and (lambda r2: r2.get("option") == value and str(r2.get("option_match", "")).startswith(("hint", "exact")))(
                lookup(ws, label, [value]))):
            # ONLY for questions marked verify_by_hint (company-specific survey wording, e.g. company_familiarity):
            # the stored answer maps to the page's option through the question's own options_hint.
            # Never generic - a hint fallback would accept "East Asian" for race (test_answers caught it 2026-11-09).
            out["ok"].append(label)
        elif str(r.get("question_id") or "").startswith("sponsor") and _yes_variant(expected) and _yes_variant(value):
            # sponsorship: any affirmative wording means the same ("Yes, now" = "Yes, I may require sponsorship for employment")
            out["ok"].append(label)
        elif str(choose_option(str(r["answer"]), [str(value)])[1]).startswith("semantic:") and not norm(str(value)).startswith("other"):
            out["ok"].append(label)
        elif work_auth_pick(ws.profile() or {}, label, [str(value)])[0] == str(value):
            # a work-authorization statement chosen by meaning ("... will require sponsorship"), read back without options
            out["ok"].append(label)
        else:
            out["mismatches"].append({"label": label, "expected": expected, "found": value, "source": r["source"]})
    out["pass"] =not (out["mismatches"] or out["missing_required"] or out["file_problems"] or out["unknown"])
    return out


# ---------------------------------------------------------------- final pre-submit review
PLACEHOLDER_RX = re.compile(r"^(select one|select\.*|choose\.*|choose one|please select\.*|--+|-select-|select an option)$")
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
DATE_RANGE_RX = re.compile(r"(?P<a>\d{1,2}/\d{4}|[A-Za-z]{3,9}\.? \d{4})\s*(?:-|to)\s*(?P<b>\d{1,2}/\d{4}|[A-Za-z]{3,9}\.? \d{4}|present|current)", re.I)


def _ym(s):
    m = re.match(r"(\d{1,2})/(\d{4})", s)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.match(r"([A-Za-z]{3})[A-Za-z]*\.? (\d{4})", s)
    if m and m.group(1).lower() in MONTHS:
        return int(m.group(2)), MONTHS.index(m.group(1).lower()) + 1
    return None


def _flag_rules(prof):
    """(regex, message) red flags that must never appear on a review page; personal ones come from the profile."""
    eeo = prof.get("eeo_voluntary", {}) or {}
    edu = json.dumps(prof.get("education", {}) or {}).lower()
    rules = [(r"\bi identify as (a|one or more)\b[^\n]{0,80}\bveterans?\b",  # not "I identify as a first-generation professional" (Gusto)
"Veteran option 'I identify as a veteran...' is selected (should be a not-a-veteran / decline option)"),
             (r"\bveteran but not a protected veteran\b", "Veteran option 'Veteran but Not a Protected Veteran' is selected (she is not a veteran)"),
             (r"\bveteran,? (just|but) not (a )?(protected|vevraa)\b", "Veteran option 'Veteran, just not protected' is selected (not a veteran)"),
             (r"\byes,? i have a disability\b", "Disability answered 'Yes, I have a disability'"),
             (r"\berror\b|\bmust not be empty\b|\binvalid\b", "The page shows an error / validation message")]
    if "arts" not in edu:
        rules.append((r"\bbachelor of arts\b", "Degree reads 'Bachelor of Arts'"))
    for pat, msg, key in ((r"\beast asian\b", "Race shows 'East Asian'", "race"), (r"\bamerican indian\b", "Race shows 'American Indian'", "race"),
                          (r"(?<![a-z])male\b", "Gender shows 'Male'", "gender")):
        if not re.search(pat, norm(str(eeo.get(key, "")))):
            rules.append((pat, msg))
    return rules


def _page_flags(prof, text, salary=None):
    out = []
    text = text or ""
    # EEO definition lists printed on the page ("American Indian or Alaska Native ... - A person having origins in ...",
    # Tanium 2026-11-09) and VEVRAA veteran definitions are explanations, not selected values
    flag_text = "\n".join(l for l in text.splitlines()
                          if not re.search(r"\ba person (having|who|with) |\bmeans (a|any) veteran\b|\bis one of the following\b", l, re.I))
    for rx, msg in _flag_rules(prof):
        m = re.search(rx, flag_text, re.I)
        if m:
            out.append(f"{msg} (found '{m.group(0)}')")
    # a current job must not carry an end date in the current/future month
    now = (date.today().year, date.today().month)
    for line in text.splitlines():
        if re.search(r"present|currently", line, re.I):
            continue
        for m in DATE_RANGE_RX.finditer(line):
            ym = _ym(m.group("b"))
            if ym and ym >= now:
                out.append(f"End date {m.group('b')} is in the current/future month - the current job should have no end date ('{line.strip()[:80]}')")
    # salary shown on the page must match the stored answer
    jp = prof.get("job_preferences", {}) or {}
    want = _num(str(salary or jp.get("desired_salary_answer") or prof.get("desired_salary_answer") or ""))
    if want:
        for line in text.splitlines():
            if re.search(r"salary|compensation|pay expectation", line, re.I) and len(line) < 220 and not re.search(r"veteran|disabilit|equal employment", line, re.I):
                got = [g for g in (_num(line) or []) if g not in (2080, 40)]  # hours/year or hours/week in "divide by 2080" instructions (DaVita 2026-11-12)
                # employer-stated range the candidate is asked to acknowledge ("...range is $155,000 - $185,000. Do you
                # acknowledge/agree this aligns...?"): fine when the whole range is at/above her floor (Cohere 2026-11-09)
                if got and re.search(r"acknowledge|agree|align|comfortable|okay with|accept", line, re.I) and min(got) >= want[0]:
                    continue
                if got and not any(g == want[0] for g in got) and not (len(got) >= 2 and got[0] <= want[0] < got[1]):
                    out.append(f"Salary on page ({line.strip()[:80]}) does not match the stored answer ({want[0]})")
    return out


def final_review(ws, review):
    """Last check before submitting. review = {company, title, fields:[{label,value,required,options?,kind?}],
    files:[names], page_text: optional full review-page text}. Returns {ok, problems, summary_table}."""
    ws = ws if isinstance(ws, Workspace) else Workspace(ws)
    review = review or {}
    fields = review.get("fields") or []
    files = [str(f) for f in (review.get("files") or [])]
    company = review.get("company", "")
    prev_co, CONTEXT["company"] = CONTEXT.get("company", ""), company or CONTEXT.get("company", "")
    try:
        return _final_review(ws, review, company)
    finally:
        CONTEXT["company"] = prev_co


def experience_location_problems(ws, page_text):
    """Read-back of the work-experience blocks on a review page ('Company' / name / 'Location' / value lines): each
    location must be the master resume's location for that employer (Comcast 2026-12-14 kept 'Clanton, Alabama')."""
    lines = [ln.strip() for ln in str(page_text or "").splitlines() if ln.strip()]
    exps = (ws.master() or {}).get("experience") or []
    out = []
    for i, ln in enumerate(lines[:-1]):
        if ln.rstrip("*").strip().lower() != "company":
            continue
        name = norm(lines[i + 1])
        e = next((e for e in exps if name and (norm(str(e.get("company", ""))) == name
                                               or norm(str(e.get("company", ""))).startswith(name) or name.startswith(norm(str(e.get("company", "")))))), None)
        if not e or not e.get("location"):
            continue
        j = next((k for k in range(i + 2, min(i + 8, len(lines) - 1)) if lines[k].rstrip("*").strip().lower() == "location"), None)
        if j is None:
            continue
        got = lines[j + 1]
        words = lambda x: set(re.findall(r"[a-z0-9]+", norm(x)))
        if not words(got) <= words(e["location"]):  # 'Hyderabad' for 'Hyderabad, India' is fine; 'Clanton, Alabama' for 'Remote' is not
            out.append(f"Work experience location for {e['company']} is {got!r}, master resume says {e['location']!r} - fix it")
    return out


def _final_review(ws, review, company):
    fields = review.get("fields") or []
    files = [str(f) for f in (review.get("files") or [])]
    prof = ws.profile() or {}
    problems = experience_location_problems(ws, review.get("page_text", ""))
    # the same file attached twice = an older upload the ATS kept (KLA 2026-11-09: previous job's same-named resume)
    dups = sorted({f for f in files if files.count(f) > 1})
    if dups:
        problems.append(f"File attached more than once (an older upload is still attached - remove it): {', '.join(dups)}")
    # daily per-company cap (config/search.json max_per_company_per_day): count today's applied rows, any submitter
    cap = (load_json(ws.config / "search.json", {}) or {}).get("max_per_company_per_day", 2)
    ckey = lambda s: re.sub(r"\b(inc|llc|corp|corporation|co|company|ltd|enterprise|the)\b|[^a-z0-9]", "", norm(s or ""))
    if company and cap:
        today = date.today().isoformat()
        same = [r for r in ws.load_tracker() if r.get("status") == "applied" and (r.get("date_applied") or "")[:10] == today
                and ckey(r.get("company")) and (ckey(r.get("company")) in ckey(company) or ckey(company) in ckey(r.get("company")))
                and not (review.get("job_id") and r.get("job_id") == review.get("job_id"))]
        if len(same) >= cap:
            problems.append(f"Daily cap reached: already {len(same)} application(s) to {company} today "
                            f"({', '.join(r.get('title', '')[:40] for r in same)}); limit is {cap} - do not submit, ask the user")
    # Greenhouse employment/education blocks (IMC, SingleStore 2026-11-09) are resume facts, not bank questions: the bank's
    # "start date" (= availability) wrongly matched "Start date month/year". Check them against the master resume instead.
    EMP_RX = re.compile(r"^(company name|title|start date (month|year)|end date (month|year)|current role|school|degree|discipline)$")
    emp = [f for f in fields if EMP_RX.match(norm(str(f.get("label", ""))))]
    fields = [f for f in fields if f not in emp]
    try:
        mr = load_json(ws.profile_dir / "master_resume.json", {}) or {}
        exps = mr.get("experience", []) or []
        comps = [norm(str(e.get("company", ""))) for e in exps]; titles = [norm(str(e.get("title", ""))) for e in exps]
        for f in emp:
            lab, val = norm(str(f.get("label", ""))), norm(str(f.get("value", "")))
            if lab == "company name" and val and not any(val in c or c.startswith(val) for c in comps):
                problems_pre = f"Employment 'Company name' {f.get('value')!r} is not an employer in the master resume"
                review.setdefault("_emp_problems", []).append(problems_pre)
            if lab == "title" and val and val not in titles:
                review.setdefault("_emp_problems", []).append(f"Employment 'Title' {f.get('value')!r} is not a title in the master resume")
    except Exception:
        pass
    v = verify_form(ws, fields)
    ai_q = list(v.get("hand_to_user", []))
    if not ai_q and is_ai_agent_question(review.get("page_text", "")):
        ai_q = [AI_AGENT_RX.search(review.get("page_text", "")).group(0)[:120]]
    for lab in ai_q:
        problems.append(f"STOP - AI-agent disclosure question on the form: '{lab[:120]}'. Do not submit; notify the user "
                        "(they submit it themselves, or the agent answers truthfully that an AI agent is applying).")
    # address shown on the page must be the profile address (old applicant profiles can prefill a previous address)
    pers = (ws.profile() or {}).get("personal", {}) or {}
    zip_, city = str(pers.get("zip") or "").strip(), norm(str(pers.get("city") or ""))
    for f in fields:
        lab, val = norm(str(f.get("label", ""))), norm(str(f.get("value", "")))
        if re.fullmatch(r"(home |street |current |mailing )?address( line 1)?|postal code|zip( code)?|city", lab) and val:
            if (lab in ("postal code", "zip", "zip code") and zip_ and zip_ not in val) or \
               (lab == "city" and city and city not in val) or \
               (lab.endswith("address") and zip_ and city and zip_ not in val and city not in val):
                problems.append(f"Address mismatch '{f.get('label')}': page has {f.get('value')!r}, profile is {pers.get('city')} {zip_} - "
                                "an old profile may have prefilled a previous address")
    # "How did you hear" = "Other" is correct when the list has no company-site option and the form's own
    # "if Other, where?" follow-up names the careers site (e.g. "LogicGate careers website").
    other_detail = [f for f in fields if re.search(r"(choose|chose|select(ed)?) other|if other|please specify|where .{0,40}hear",
                                                       str(f.get("label", "")), re.I)
                    and re.search(r"careers? (web ?site|site|page)|company (web ?site|site)", str(f.get("value", "")), re.I)]
    # Per-application verified facts (e.g. "have you applied here before?" read from the candidate's own account history):
    # review["verified_overrides"] = {label: {"value": ..., "source": "<where it was verified>"}}. A label is accepted
    # only if the page value equals the stored value AND a source is given; every override is echoed in the result.
    vo = {norm(k): x for k, x in (review.get("verified_overrides") or {}).items()
          if isinstance(x, dict) and str(x.get("source", "")).strip()}
    def _ok_override(label, value):
        x = vo.get(norm(str(label)))
        return bool(x) and norm(str(x.get("value", ""))) == norm(str(value))
    v["mismatches"] = [m for m in v["mismatches"] if not _ok_override(m.get("label"), m.get("found"))]
    v["unknown"] = [u for u in v["unknown"] if not _ok_override(u.get("label"), u.get("value"))]
    # Workday shows "No Response" for an optional question that was left blank (KLA: Facebook / Twitter handle): nothing to verify
    v["unknown"] = [u for u in v["unknown"] if norm(str(u.get("value") or "")) not in ("no response", "not answered", "n/a")]
    # an optional question left blank shows as "No Response" (HP: start date, notice period): not a wrong answer
    v["mismatches"] = [m for m in v["mismatches"] if norm(str(m.get("found") or "")) not in ("no response", "not answered")]
    for m in v["mismatches"]:
        if (norm(str(m.get("found", ""))) == "other"
                and _canon(norm(str(m.get("expected", "")))) == "company careers website"):
            # the runner picks "Other" only when the list has no company-site / website option (semantic_pick)
            continue
        # jobs discovered through LinkedIn job alerts (job_id "li:...") truthfully came from LinkedIn: "LinkedIn" /
        # "LinkedIn job post" is the honest how-heard answer there (Vaishnavi 2026-11-09: "linked in ... anything is fine")
        co_word = (norm(company).split() or [""])[0]
        her_li = any(e.get("source") == "user_correction" and re.match(r"linked ?in\b", norm(str(e.get("answer", ""))))
                     and co_word and co_word in norm(str(e.get("example", ""))) and "hear" in norm(str(e.get("example", "")))
                     for e in (load_json(_ws_bank_path(ws), {}) or {}).get("answers", []))
        # her standing rule, recorded in the workspace bank ("how_heard_job_sites_ok"): any job-posting site is fine
        any_site_ok = bool((load_json(_ws_bank_path(ws), {}) or {}).get("how_heard_job_sites_ok"))
        if ((str(review.get("job_id", "")).startswith("li:") or her_li or any_site_ok) and re.match(r"linked ?in\b", norm(str(m.get("found", ""))))
                and _canon(norm(str(m.get("expected", "")))) == "company careers website"):
            continue
        # long EEO paragraph naming several topics: accept the value when it is her correct answer for one of them
        # (same rule as lookup(); Comcast's race question matched the gender rule, 2026-11-23)
        if len(str(m.get("label", ""))) > 120 and m.get("found"):
            alts = [_lookup_one(ws, k, [str(m["found"])]) for k in ("What is your race/ethnicity?", "What is your gender?", "What is your veteran status?")]
            if any(x.get("status") == STATUS_OK and x.get("option") for x in alts):
                continue
        # the company's own domain as the source ("Nationwide.com" on Nationwide's form) is its careers site
        dom = re.fullmatch(r"(?:careers?\.|jobs\.)?([a-z0-9&-]{3,30})\.(com|org|net)", norm(str(m.get("found", ""))))  # also "Careers.Homedepot.com"
        if dom and _canon(norm(str(m.get("expected", "")))) == "company careers website" \
                and dom.group(1) in re.sub(r"[^a-z0-9]", "", norm(company)):
            continue
        problems.append(f"Mismatch '{m['label']}': page has {m.get('found')!r}, expected {m.get('expected')!r}")
    problems += review.pop("_emp_problems", [])
    # required employment fields that are empty: only the end date of a current role may stay empty
    cur_role = any(norm(str(f.get("label", ""))) == "current role" and norm(str(f.get("value", ""))) in ("checked", "yes", "true") for f in emp)
    for f in emp:
        lab, val = norm(str(f.get("label", ""))), norm(str(f.get("value", "")))
        if f.get("required") and (not val or PLACEHOLDER_RX.match(val)) and not (cur_role and lab.startswith("end date")):
            problems.append(f"Required field still a placeholder: {f.get('label')} = {f.get('value')!r}" if val
                            else f"Required field empty: {f.get('label')}")
    for lab in v["missing_required"]:
        if _ok_override(lab, ""):
            continue
        problems.append(f"Required field empty: {lab}")
    for f in v["file_problems"]:
        problems.append(f"File problem '{f['label']}': {f['problem']}")
    for u in v["unknown"]:
        problems.append(f"No stored answer for '{u['label']}' (value {u['value']!r}) - confirm with the user, then record_answer")
    for f in fields:
        val = str(f.get("value") or "").strip()
        if f.get("required") and val and PLACEHOLDER_RX.match(norm(val)):
            problems.append(f"Required field still a placeholder: {f.get('label')} = {val!r}")
    # files: resume carries the company slug; cover-letter slot holds a CoverLetter file
    cslug = re.sub(r"[^a-z0-9]", "", norm(company))[:30]
    flat = lambda n: re.sub(r"[^a-z0-9]", "", n.lower())
    is_cover = lambda n: bool(re.search(r"\bcover\b|coverletter", n.replace("_", " "), re.I))  # word only: "Discovery" contains "cover" (WBD 2026-11-10)
    # file slots: explicit file fields, or SHORT labels naming a resume/CV/cover letter. A long question that merely
    # mentions "resume" (FIS: "...AI tools to screen my resume, application...") is not an upload slot.
    slots = [(f, str(f.get("value") or "")) for f in fields
             if f.get("kind") == "file" or (re.search(r"resume|\bcv\b|cover letter", norm(f.get("label", "")))
                                            and len(norm(f.get("label", ""))) <= 60)]
    resume_names = [val for f, val in slots if re.search(r"resume|\bcv\b", norm(f.get("label", ""))) and "cover" not in norm(f.get("label", "")) and val]
    resume_names = resume_names or [n for n in files if re.search(r"resume|\bcv\b", n, re.I) and not is_cover(n)]
    cover_slots = [(f, val) for f, val in slots if "cover" in norm(f.get("label", "")) and not re.search(r"resume|\bcv\b", norm(f.get("label", "")))]
    folder = None
    if cslug and ws.apps.exists():
        folder = next((d for d in sorted(ws.apps.iterdir()) if d.is_dir() and flat(d.name.split("_")[0])[:12] == cslug[:12]), None)
    folder_resumes = {p.name.lower() for p in folder.glob("Resume*")} if folder else set()
    if not resume_names:
        problems.append("No resume file is attached")
    for n in resume_names:
        if is_cover(n):
            problems.append(f"Cover letter file '{n}' is in the resume slot")
        # resume names carry a truncated company slug ("Financial_Industry_Regulatory" for "...Authority"): match 20 chars
        elif cslug and cslug[:20] not in flat(n) and n.lower() not in folder_resumes:
            problems.append(f"Resume file '{n}' does not contain the company name '{company}' - wrong tailored resume?")
    for f, val in cover_slots:
        if not val:
            if f.get("required"):
                problems.append("Cover-letter slot is empty")
        elif not is_cover(val) or "resume" in val.lower():
            problems.append(f"Cover-letter slot holds '{val}', not a CoverLetter file")
        elif cslug and cslug not in flat(val):
            problems.append(f"Cover letter '{val}' does not contain the company name '{company}'")
    problems += _page_flags(prof, review.get("page_text") or "", review.get("desired_salary"))
    seen = set()
    problems = [p for p in problems if not (p in seen or seen.add(p))]
    bad = {m["label"] for m in v["mismatches"]} | set(v["missing_required"]) | {f["label"] for f in v["file_problems"]}
    table = [{"field": f.get("label", ""), "value": f.get("value", ""), "required": bool(f.get("required")),
              "status": "PROBLEM" if f.get("label") in bad else ("TICK-BY-USER" if f.get("label") in v["user_must_tick"] else "ok")}
             for f in fields]
    table += [{"field": "file", "value": n, "required": False, "status": "ok"} for n in files]
    return {"ok": not problems, "company": company, "title": review.get("title", ""), "problems": problems,
            "user_must_tick": v["user_must_tick"], "essays": v["essays"], "hand_to_user": ai_q, "summary_table": table,
            "verified_overrides": [{"label": k, **x} for k, x in vo.items()]}
