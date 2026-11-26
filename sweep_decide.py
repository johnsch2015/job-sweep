"""
sweep_decide.py — DECISION LAYER for job_sweep.py.

WHY THIS EXISTS
───────────────
job_sweep.py was built to RANK postings, and every ambiguous signal in it is
resolved the same way: "cap, don't drop" — push the row into the near-miss band
and let a human read the JD. That was right while the filters were young.
It later inverted: across several runs, matches surfaced but none led to an
application, and every pass came from re-reading a JD the sweep had already
downloaded.

The ranking is not the problem. What was missing is a layer that SPENDS the
evidence already in hand and returns a decision.

This module answers one question per posting — APPLY / REVIEW / PASS — and
names the rule that decided it.

THE REVIEW BUDGET IS THE POINT.
REVIEW means "a MATERIAL fact is genuinely unknowable from the text we hold."
It does not mean "unsure", it is not a hedge, and it is not where a rule goes
when it is hard to write. A row whose JD runs 900+ characters and never once
says remote is not unknown — that is an on-site posting, and on-site outside
the home metro is a standing exclusion. Deciding it here is the entire job.

WHAT THIS DELIBERATELY DOES NOT DO
──────────────────────────────────
No tool-stack substring penalties. A block of them was once added to
NEGATIVES (tenable, bitsight, archer, hyperproof …) and caused the documented
"fewer and worse results" regression: they are mainstream tools that appear in
exactly the targeted roles, a -30 knocked rows out of the enrichment window
so they could never recover, and one entry was simultaneously
a target employer. Tool-stack fit is a judgment for ai_score(), which reads the
whole JD. Nothing here re-litigates that.
"""

import re

# ══════════════════════════════════════════════════════════════════════
# WORK MODEL
# ══════════════════════════════════════════════════════════════════════
# Standing rule: fully remote is fine anywhere; HYBRID and
# ON-SITE are fine ONLY in the home metro. The sweep already knew this — it
# just had no way to conclude "on-site" and so concluded nothing.
#
# Precedence is load-bearing: STRUCTURED field, then strong-remote language,
# then hybrid, then on-site. Remote beats hybrid deliberately — remote JDs
# routinely carry "hybrid options available" boilerplate, and a posting that
# says "fully remote" once and "hybrid" once is remote.

_REMOTE_STRONG_RE = re.compile(
    r"\b(fully\s+remote|100\s*%\s*remote|remote[-\s]first|work\s+from\s+anywhere"
    r"|remote\s*\(\s*u\.?s\.?a?\.?\s*\)|u\.?s\.?[-\s]remote|remote\s*[-–]\s*u\.?s\.?"
    r"|remote\s+position|remote\s+role|remote\s+opportunity|this\s+is\s+a\s+remote"
    r"|telecommut\w*|work\s+from\s+home|working\s+at\s+home|home[-\s]based)\b", re.I)

# SPELLED-OUT DAY COUNTS. One posting said "be in the office
# three days per week, Tuesday, Wednesday and Thursday and work remotely on
# Mondays and Fridays". Every count branch below required a DIGIT, so nothing
# matched, the JD read as silent, and the demoted is_remote keyword scan won:
# the row was decided "remote — confirm the state is eligible" for a
# hybrid role. Numerals one–five are now accepted wherever \d was.
_NUM_WORD = r"(?:\d|one|two|three|four|five)"
_HYBRID_RE = re.compile(
    r"\bhybrid\b"
    r"|\b" + _NUM_WORD + r"\s*(?:\+|-|to|or)?\s*" + _NUM_WORD + r"?\s*days?\s+(?:per|a|each)\s+week\s+"
    r"(?:in\s+(?:the\s+)?office|on[-\s]?site|onsite|in[-\s]?office)"
    r"|\b(?:in\s+(?:the\s+)?office|on[-\s]?site|onsite)\s+" + _NUM_WORD + r"\s*(?:\+)?\s*days?\b", re.I)

_ONSITE_RE = re.compile(
    r"\b(on[-\s]?site|onsite|in[-\s]?office|in[-\s]?person)\b"
    r"|\bnot\s+a\s+remote\b|\bno\s+remote\b|\bremote\s+work\s+is\s+not\b"
    r"|\bthis\s+(?:position|role)\s+is\s+not\s+remote\b", re.I)

# "on-site as needed" / "occasional on-site" describe a remote or hybrid role,
# not an on-site one. Checked in the 30 characters that follow the match.
_ONSITE_SOFT_RE = re.compile(
    r"^\W{0,4}(as\s+needed|occasionally|when\s+(?:needed|required)|periodically"
    r"|from\s+time\s+to\s+time|quarterly|annually|for\s+(?:team\s+)?onboarding)", re.I)


# Patterns for the LOCATION FIELD specifically. Deliberately
# looser than _REMOTE_STRONG_RE: a location field is a structured-ish slot, so
# a bare "Remote" there means the work model, whereas a bare "remote" in prose
# can be noise ("remote access", "remote desktop"). Hybrid is tested FIRST so
# "Austin, TX (Hybrid Remote)" resolves to hybrid, not remote.
_LOC_REMOTE_RE = re.compile(r"\bremote\b|\bwork\s+from\s+home\b|\bwfh\b"
                            r"|\btelecommut\w*|\bvirtual\b|\banywhere\b", re.I)
_LOC_HYBRID_RE = re.compile(r"\bhybrid\b", re.I)


def work_model(job, jd):
    """('remote'|'hybrid'|'onsite'|'unknown', evidence string)."""
    # DEMOTED FROM SHORT-CIRCUIT TO LAST RESORT. This sat at the
    # top of the function and pre-empted every check below it, including
    # _ONSITE_RE. It is not a structured flag: JobSpy derives it by substring
    # scan over title+description+location (see job_sweep._needs_location_cap
    # for the full note). A posting reached APPLY as "remote" while its JD
    # said on-site most days — the on-site
    # branch was never reached. It now runs AFTER the JD has had its say,
    # just above the "unknown" return, so explicit evidence always wins.
    wfh = str(job.get("wfh_type", "") or "")
    if re.search(r"remote", wfh, re.I) and not re.search(r"hybrid", wfh, re.I):
        return "remote", f"source work_from_home_type={wfh!r}"
    if re.search(r"hybrid", wfh, re.I):
        return "hybrid", f"source work_from_home_type={wfh!r}"

    rt = str(job.get("remote_type", "") or "").lower()
    if rt:
        if "remote" in rt and "hybrid" not in rt:
            return "remote", f"Workday remoteType={rt!r}"
        if "hybrid" in rt:
            return "hybrid", f"Workday remoteType={rt!r}"
        if "on-site" in rt or "onsite" in rt or "office" in rt:
            return "onsite", f"Workday remoteType={rt!r}"

    # THE LOCATION FIELD IS EVIDENCE AND WAS BEING THROWN AWAY.
    # A strong-fit, genuinely remote compliance role arrived from Greenhouse
    # with location='Remote - USA' and was PASSED as "JD NEVER STATES REMOTE",
    # killed by a rule reading a blob that never contained the word "Remote"
    # printed in its own verdict line. job_sweep._needs_location_cap() DOES read location
    # (REMOTE_SIGNAL_RE over title+location+summary) and correctly let it
    # through at 83; this module then overrode it. That is exactly the drift
    # this file's docstring says must not happen.
    loc_field = str(job.get("location", "") or "")
    if _LOC_HYBRID_RE.search(loc_field):
        return "hybrid", f"location field says {loc_field!r}"
    if _LOC_REMOTE_RE.search(loc_field):
        return "remote", f"location field says {loc_field!r}"

    blob = f"{job.get('title','')} {jd}"
    m = _REMOTE_STRONG_RE.search(blob)
    if m:
        return "remote", f"JD says {m.group(0)!r}"
    m = _HYBRID_RE.search(blob)
    if m:
        return "hybrid", f"JD says {m.group(0)!r}"
    for m in _ONSITE_RE.finditer(blob):
        if _ONSITE_SOFT_RE.match(blob[m.end():m.end() + 34]):
            continue                      # "on-site as needed" — not an on-site role
        return "onsite", f"JD says {m.group(0)!r}"
    # The demoted is_remote flag, as a weak last resort only.
    # Reaching here means the location field and the JD said nothing either
    # way, so a substring hit is better than nothing — but it is labelled
    # honestly now, not as a "structured flag".
    if job.get("is_remote") is True:
        return "remote", ("aggregator is_remote=True (keyword scan, "
                          "unconfirmed — no work model stated in the JD)")
    return "unknown", ""


# ══════════════════════════════════════════════════════════════════════
# REMOTE-STATE ELIGIBILITY
# ══════════════════════════════════════════════════════════════════════
# A "Remote" posting is not remote to a Colorado resident if Colorado is not on
# the employer's eligible-state list. One posting enumerated ~46 states with CO
# absent (a common pay-transparency-law omission); another restricted hiring to
# three states and kept resurfacing after being passed. job_sweep.py already checks
# this, but ONLY for Workday rows carrying _wd_all_locations
# (_wd_enumerated_states_exclude_colorado); every LinkedIn/Dice/ATS row where
# the list lives in JD PROSE was unprotected.

_STATES = {
 "alabama":"AL","alaska":"AK","arizona":"AZ","arkansas":"AR","california":"CA",
 "colorado":"CO","connecticut":"CT","delaware":"DE","florida":"FL","georgia":"GA",
 "hawaii":"HI","idaho":"ID","illinois":"IL","indiana":"IN","iowa":"IA",
 "kansas":"KS","kentucky":"KY","louisiana":"LA","maine":"ME","maryland":"MD",
 "massachusetts":"MA","michigan":"MI","minnesota":"MN","mississippi":"MS",
 "missouri":"MO","montana":"MT","nebraska":"NE","nevada":"NV",
 "new hampshire":"NH","new jersey":"NJ","new mexico":"NM","new york":"NY",
 "north carolina":"NC","north dakota":"ND","ohio":"OH","oklahoma":"OK",
 "oregon":"OR","pennsylvania":"PA","rhode island":"RI","south carolina":"SC",
 "south dakota":"SD","tennessee":"TN","texas":"TX","utah":"UT","vermont":"VT",
 "virginia":"VA","washington":"WA","west virginia":"WV","wisconsin":"WI",
 "wyoming":"WY","district of columbia":"DC",
}
_STATE_ABBRS = set(_STATES.values())

# ALLOW-list cue: the sentence enumerates where the employer CAN hire.
_ALLOW_CUE_RE = re.compile(
    r"(?:hire|employ|work|reside|residing|located|eligible|available|approved|"
    r"authorized|registered|operate)\w*[^.\n]{0,90}?following\s+states"
    r"|following\s+(?:approved\s+)?(?:u\.?s\.?\s+)?states"
    r"|residents?\s+of\s+(?:the\s+following|these)\s+states"
    r"|only\s+(?:able\s+to\s+|able\s+to\s+)?(?:hire|employ|consider)[^.\n]{0,80}"
    r"(?:in|from|within)\s+the\s+(?:following\s+)?states"
    r"|(?:eligible|approved|available)\s+(?:for\s+(?:hire|employment)\s+)?"
    r"in\s+the\s+following", re.I)

# DENY-list cue: the sentence enumerates where the employer CANNOT hire.
_DENY_CUE_RE = re.compile(
    r"(?:unable|not\s+able|cannot|can\s?not|do\s+not|does\s+not|will\s+not|ineligible)"
    r"[^.\n]{0,70}?(?:hire|employ|consider|accept)[^.\n]{0,70}?"
    r"(?:in|from|residents?\s+of|candidates?\s+in)"
    r"|not\s+(?:available|open|eligible)\s+to\s+residents?\s+of"
    r"|excluding\s+(?:the\s+)?(?:following\s+)?states"
    r"|except\s+(?:for\s+)?(?:residents?\s+of\s+)?", re.I)

_MIN_ALLOW_STATES = 5   # guards against "our offices in Texas and Ohio"


def _states_in(seg):
    found = set()
    low = seg.lower()
    for name, ab in _STATES.items():
        if re.search(r"\b" + re.escape(name) + r"\b", low):
            found.add(ab)
    for ab in re.findall(r"\b([A-Z]{2})\b", seg):
        if ab in _STATE_ABBRS:
            found.add(ab)
    return found


def state_eligibility(jd):
    """(colorado_ok, evidence). colorado_ok is True / False / None(unknown)."""
    if not jd:
        return None, ""
    for m in _ALLOW_CUE_RE.finditer(jd):
        seg = jd[m.end():m.end() + 900]
        st = _states_in(seg)
        if len(st) >= _MIN_ALLOW_STATES:
            if "CO" in st:
                return True, f"eligible-state list names Colorado ({len(st)} states)"
            return False, (f"remote eligible-state list enumerates {len(st)} states "
                           f"and Colorado is NOT among them")
    for m in _DENY_CUE_RE.finditer(jd):
        seg = jd[m.end():m.end() + 400]
        st = _states_in(seg)
        if "CO" in st:
            return False, "JD names Colorado on an EXCLUDED-state list"
    return None, ""


# ══════════════════════════════════════════════════════════════════════
# SHIFT WORK
# ══════════════════════════════════════════════════════════════════════
# Overnight / rotating shift work is a standing hard exclusion. On-call is NOT
# — on-call was removed from the exclusions deliberately, so the guard below
# must never fire on an on-call rotation. One JD's "Participate in our 24x7
# shift rotation" sat in the body and only ever cost -30 in NEGATIVES,
# which sinks a role toward near-miss instead of dropping it.

_SHIFT_RE = re.compile(
    r"\b(?:shift\s+rotation|rotating\s+shifts?|rotational\s+shifts?|shift\s+schedule)\b"
    r"|\b(?:night|overnight|graveyard|swing|weekend)\s+shifts?\b"
    r"|\b24\s*[x/×]\s*7\b[^.\n]{0,70}?\bshift\b"
    r"|\bshift\b[^.\n]{0,40}?\b24\s*[x/×]\s*7\b"
    r"|\bwork\s+(?:a\s+|rotating\s+)?(?:8|10|12)[-\s]?hour\s+shifts?\b"
    # A SOC Analyst posting said "working within one of our SOC
    # shifts", which named no time of day, no rotation and no hour count, so
    # every branch above missed it. Both additions require a possessive or the
    # literal token "SOC", which keeps them clear of "shift left" — an appsec
    # phrase common in exactly the JDs this scans.
    r"|\bsoc\s+shifts?\b"
    r"|\b(?:one\s+of\s+)?(?:our|their)\s+(?:\w+\s+){0,2}shifts?\b", re.I)

_ONCALL_NEAR_RE = re.compile(r"on[-\s]?call", re.I)


def shift_work(jd):
    """(True, evidence) when the JD states shift work. On-call never counts."""
    for m in _SHIFT_RE.finditer(jd or ""):
        window = (jd[max(0, m.start() - 60):m.end() + 60])
        if _ONCALL_NEAR_RE.search(window):
            continue          # "24x7 on-call rotation" is explicitly allowed
        return True, f"JD states {m.group(0)!r}"
    return False, ""


# ══════════════════════════════════════════════════════════════════════
# OT / ICS
# ══════════════════════════════════════════════════════════════════════
# Industrial control systems security is a separate discipline from the
# target lane. An "OT/ICS Cyber Security Specialist" posting took FULL title
# credit off the substring "security specialist" — a commutable location and a
# strong pay band are exactly why it would keep scoring well, and none of it is
# relevant.

_OT_ICS_RE = re.compile(
    r"\b(ot\s*/\s*ics|ics\s*/\s*ot|\bot\s+security|operational\s+technology"
    r"|industrial\s+control\s+system|\bscada\b|\bhmi\b|iec\s*62443|isa\s*99"
    r"|purdue\s+model|process\s+control\s+network|plant\s+floor)\b", re.I)


def ot_ics_role(title, jd):
    m = _OT_ICS_RE.search(title or "")
    if m:
        return True, f"title names {m.group(0)!r} — industrial control systems lane"
    hits = _OT_ICS_RE.findall(jd or "")
    if len(hits) >= 3:
        return True, f"JD is OT/ICS-dominant ({len(hits)} references)"
    return False, ""


# ══════════════════════════════════════════════════════════════════════
# THE VERDICT
# ══════════════════════════════════════════════════════════════════════

APPLY, REVIEW, PASS = "APPLY", "REVIEW", "PASS"

# A JD this long that never once says "remote" is not ambiguous about its work
# model — it is an on-site posting. Below this we admit we do not know.
RICH_JD_CHARS = 900


def jd_text(job):
    return job.get("_full") or job.get("summary") or ""


def employment_flag(job):
    """Human-readable label when the SOURCE says this is not a plain full-time
    direct-hire posting, else None. Reads job["employment_type"], now captured
    from JobSpy job_type, Lever commitment, Ashby employmentType and Dice.
    A contract role once reached APPLY at 76.
    A FLAG, never a drop: W-2 contract and C2H can be acceptable (see the configured
    contract floors), but never an APPLY without a human looking at the arrangement."""
    et = re.sub(r"[^a-z]+", " ", str(job.get("employment_type") or "").lower()).strip()
    if not et:
        return None
    if "third party" in et:
        return "THIRD-PARTY (agency) listing"
    if "contract" in et:
        return "CONTRACT"
    if "temp" in et or "per diem" in et or "perdiem" in et:
        return "TEMPORARY"
    if "intern" in et:
        return "INTERNSHIP"
    if "part" in et and "full" not in et:
        return "PART-TIME"
    return None


def decide(job, ctx):
    """Return (verdict, [reasons]). ctx supplies job_sweep's own helpers so the
    two modules cannot drift on what 'home metro' or 'stale' means."""
    jd = jd_text(job)
    loc = (job.get("location") or "").strip()
    denver = ctx["is_denver_metro"](loc)
    # Commutability has a fuzzy edge (transit-only commute, ~15 mi). Towns at
    # that edge are a human call (exact site, route), so they REVIEW.
    border = (not denver) and ctx.get("is_metro_borderline", lambda _l: False)(loc)
    reasons, flags = [], []

    # ── hard exclusions, in order of how cheaply they settle the question ──
    ok, why = ot_ics_role(job.get("title", ""), jd)
    if ok:
        return PASS, [f"OFF-LANE: {why}"]

    ok, why = shift_work(jd)
    if ok:
        return PASS, [f"SHIFT WORK: {why} — standing exclusion"]

    model, ev = work_model(job, jd)
    co_ok, co_why = state_eligibility(jd)

    if model == "remote":
        if co_ok is False:
            return PASS, [f"REMOTE BUT NOT TO COLORADO: {co_why}"]
        reasons.append(f"remote ({ev})")
        # UNCONFIRMED REMOTE IS NEVER AN APPLY. When the only
        # remote evidence is the last-resort aggregator is_remote flag, nothing
        # the employer wrote says remote. LinkedIn's flag is a bare substring
        # scan; it put a hybrid role and an on-site role (whose JD's only
        # "remote" was "remote access risks") on the APPLY list in consecutive runs. Indeed's flag
        # is exempt: its implementation also checks a structured attributes
        # chip (see the note in job_sweep._needs_location_cap). Watch:* rows
        # don't record which site they came from, so they are flagged too.
        if ev.startswith("aggregator is_remote") and \
                not str(job.get("source", "")).lower().startswith("indeed"):
            flags.append("UNCONFIRMED REMOTE: only the aggregator's keyword scan says "
                         "remote and the JD states no work model — check the "
                         "employer's own posting before treating it as remote")
        if co_ok is True:
            reasons.append(co_why)
        elif re.search(r"\bstates?\b", jd or "", re.I) and len(jd) > RICH_JD_CHARS:
            flags.append("remote, but confirm Colorado is an eligible state")
    elif model in ("hybrid", "onsite"):
        if denver:
            reasons.append(f"{model} in home metro — commutable ({ev})")
        elif border:
            flags.append(f"BORDERLINE COMMUTE: {model} at {loc} — at the edge of the commute radius; "
                         "check the exact site and transit route before spending time")
        else:
            return PASS, [f"OUTSIDE HOME METRO {model.upper()}: {loc or 'location unstated'} ({ev})"]
    else:                                   # unknown work model
        if denver:
            reasons.append(f"home metro ({loc}) — work model unstated but commutable either way")
        elif border:
            flags.append(f"BORDERLINE COMMUTE: {loc} — at the edge of the commute radius and work model "
                         "unstated; check the site and transit route")
        elif not loc:
            if len(jd) >= RICH_JD_CHARS:
                return PASS, ["GEOGRAPHY UNKNOWN: location field empty and a "
                              f"{len(jd)}-char JD never states remote"]
            flags.append("location field EMPTY and the JD is too thin to settle it")
        else:
            if len(jd) >= RICH_JD_CHARS:
                return PASS, [f"OUTSIDE HOME METRO, JD NEVER STATES REMOTE: {loc} — "
                              f"{len(jd)}-char JD with no remote language reads as on-site"]
            flags.append(f"outside home metro ({loc}) and the JD is too thin to settle the work model")

    # ── material unknowns that do NOT settle to a pass ──
    age = ctx["posting_age_days"](job.get("posted_on") or job.get("date_posted", ""))
    if age is None:
        flags.append(f"NO POSTING DATE from {job.get('source','?')} — "
                     "age unknown; judge staleness from the posting itself")
    else:
        reasons.append(f"{age}d old")

    if job.get("_salary_near_floor") is not None:
        t = job["_salary_near_floor"]
        flags.append(f"band tops at ${t:,.0f}, under the ${ctx['min_salary']:,.0f} "
                     "floor — your call, the floor is a walk-away number not a filter")

    # A Senior-titled row in the exact target title band whose JD never
    # states a year count. It used to be deleted at preflight (that rule once
    # removed a role worth applying to); it now arrives here instead. The
    # band is the unknown, so this is a REVIEW by construction — never an APPLY.
    if job.get("_senior_unknown_band"):
        flags.append("SENIOR title in your target band, but the JD states NO year "
                     "requirement anywhere — check the band before spending time")

    if job.get("_senior_rescue_years") is not None:
        f0, c0 = job["_senior_rescue_years"], job["_senior_rescue_ceiling"]
        if f0 == c0:
            flags.append(f"SENIOR title rescued on a single '{f0} years' mention — "
                         "weak evidence, confirm the real band")
        else:
            flags.append(f"SENIOR title kept — JD states {f0}-{c0} yrs; confirm the band")

    _emp = employment_flag(job)
    if _emp:
        flags.append(f"EMPLOYMENT TYPE per {job.get('source','source')}: {_emp} — W-2 contract/C2H is acceptable "
                     "(within the configured contract floors; no C2C/1099-only); confirm pay, length and W-2 "
                     "before spending time")

    # A blank company field means the tracker check (applied /
    # passed) had nothing to match, so a known pass can come back as APPLY.
    # It happened: a row arrived via Indeed with company "nan". Never an APPLY.
    if not (job.get("company") or "").strip():
        flags.append("EMPLOYER UNKNOWN: the source gave no company, so the tracker "
                     "check could not run — identify the employer before anything else")
    if job.get("_dup_risk"):
        flags.append("company already appears in the tracker as applied-to — "
                     "confirm this is a different req")
    if job.get("_passed_risk"):
        # One employer had both a pass and a submitted application on file;
        # the label said only "PREVIOUSLY PASSED".
        if job.get("_dup_risk"):
            return PASS, ["ALREADY APPLIED at this company (tracker shows a submitted "
                          "application) and a pass is also on file — skip unless this "
                          "is a genuinely different req"]
        return PASS, ["PREVIOUSLY PASSED at this company — the tracker holds a "
                      "confirmed pass; reopen only if the JD itself changed"]
    # A ROLE-level pass is about one req, not the employer.
    if job.get("_passed_role_risk"):
        flags.append("ROLE-LEVEL pass on file for a different req at this company — "
                     "the employer is not excluded; read the tracker note before deciding")
    if job.get("_ghost_risk"):
        flags.append("ghost-risk: unknown company, no location/salary, thin description")

    # API budget pause. Deliberately a REASON, not a flag: every
    # rule in this module is deterministic and still ran, so forcing the whole
    # report to REVIEW would recreate exactly the "cap everything, let a human
    # sort it out" failure this module exists to end. What it does change is
    # that nothing judged CONTENT fit — depth calibration, required-tooling
    # gaps — so the note rides along on every row.
    if ctx.get("ai_scored") is False:
        note = ("⏸ scored on keywords only (AI paused) — wrapper rules all ran, "
                "but NO depth/tooling check; verify content fit yourself")
        reasons = reasons + [note]

    if flags:
        return REVIEW, reasons + flags
    return APPLY, reasons
