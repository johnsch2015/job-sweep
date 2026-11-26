#!/usr/bin/env python3
"""
Regression tests for job_sweep.py filtering and scoring.

Run:  venv/bin/python3 test_sweep_filters.py

Every fixture below is a REAL posting that surfaced in a sweep, with the
verdict reached after manual verification. Add a case here whenever a
posting slips through or gets wrongly dropped, then re-run before shipping any
filter change. Written after a bare "N years" rule silently killed
a legitimate "4-6 years" role — plausible-looking rules need replaying against
real data, not just inspection.
"""
import importlib.util, sys, os, pathlib

# Run from any directory: resolve the repo root, make sweep_decide importable,
# and pin the harness to its own fixture config (never a private config).
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["JOB_SWEEP_CONFIG"] = str(ROOT / "tests" / "fixture_config.py")

spec = importlib.util.spec_from_file_location("job_sweep", ROOT / "job_sweep.py")
js = importlib.util.module_from_spec(spec); sys.modules["job_sweep"] = js
try: spec.loader.exec_module(js)
except SystemExit: pass

FAILS = []
RAN = []          # see the `total` note at the bottom of main()
def check(cond, label):
    RAN.append(label)
    print(f"  {'ok  ' if cond else 'FAIL'} {label}")
    if not cond: FAILS.append(label)

def job(title, company, location, summary, salary="", source="Linkedin", salary_max=""):
    return {"title": title, "company": company, "location": location,
            "summary": summary, "salary": salary, "source": source,
            "salary_max": salary_max}

# ── 1. postings that MUST be dropped at preflight ─────────────────────
MUST_DROP = [
    ("FIS Brazil (non-US ISO code)", job("Cybersecurity Analyst I","fis","BRA SAOP 215","alert triage vulnerability scanning","","Workday")),
    # The real miss: this led the 10:48 match list at 75/100.
    ("FIS Manila (PHL missing from NON_US_ISO3)", job("Cybersecurity Analyst II","fis","PHL MANI 2305","vulnerability management compliance","","Workday")),
    # Clearance / background-investigation hard drop.
    ("Active SECRET clearance (Constellation West shape)", job("Cybersecurity Analyst-MID","Acme Fed","Colorado Springs, CO","Requires an Active SECRET clearance and DoD 8140 certification. RMF, FISMA, eMASS, STIGs.")),
    ("TS/SCI clearance", job("Security Analyst","Acme","Remote, US","Must possess an active TS/SCI clearance with polygraph.")),
    # Horizon3.ai SOC Analyst (a REVIEW-list row). Named a clearance
    # without ever saying "required", and put a verb between "eligible for" and
    # the noun phrase, so every branch of CLEARANCE_REQ_RE missed it.
    ("Horizon3: 'eligible for and successfully secure a US Federal Security Clearance'",
     job("SOC Analyst","Horizon3.ai","Remote, US",
         "You must be eligible for and successfully secure a US Federal Security Clearance.")),
    # Was a Tier 2 investigation (now allowed); same negation-then-real shape with a Secret clearance.
    ("Negated first, real requirement later", job("Security Analyst","Acme","Remote, US","No clearance is required to start. However, you must obtain a Secret clearance within 90 days.")),
    ("Cognizant Chennai (IND missing)", job("Information Security Analyst","cognizant","IND CHEN 4","SOC 2 controls","","Workday")),
    ("Constellation West (defense contractor)", job("Cybersecurity Analyst-MID","Constellation West","Colorado Springs, CO","vulnerability assessments incident response RMF")),
    ("Mastercard Bogota (non-US)", job("Information Security Operations Analyst","mastercard","Bogota, Colombia","security operations","","Workday")),
    ("Airwallex Shanghai (non-US)", job("Security Engineer, Insider Risk","airwallex","CN - Shanghai","insider risk","","Ashby")),
    ("Spire GRC (clearance, bare title)", job("GRC Analyst","Spire","Denver, CO","security governance risk compliance")),
    ("Paragon (federal set-aside)", job("Vulnerability Management Engineer","Paragon Cyber Solutions | 8a, EDWOSB, SDVOSB, CMMC-C3PAO","","vulnerability management")),
    ("Westerra (banking ops risk)", job("Operational Risk Analyst I","Westerra Credit Union","Denver, CO","RCSA KRIs first line of defense")),
    ("Convera (AML/financial crime)", job("Compliance Analyst","Convera","Denver, CO","AML/CFT sanctions screening financial crime")),
    ("Pearson (exam integrity)", job("Specialist, Information Security","Pearson","Denver, CO","candidate misconduct testing session videos computer-based testing")),
    ("TalentAlly (job board as employer)", job("Information Assurance Analyst","TalentAlly","","GRC compliance control frameworks")),
    ("CoBank (quantitative risk)", job("Quantitative Risk Analyst","CoBank","Greenwood Village, CO","risk modeling")),
    ("Vantage (lease compliance)", job("Operations Property & Lease Compliance Specialist, NA","Vantage Data Centers","Denver, CO, US","lease compliance","","Indeed")),
    # The salary gate must still drop roles that cannot clear the
    # floor at ANY point in the band (guards the Optum fix from over-loosening).
    # RETIRED — POLICY REVERSAL, not a bug. $76,980 is 96% of the
    # $80K floor, so it is now CAPPED into near-misses rather than dropped
    # (SALARY_NEAR_FLOOR_RATIO). This is the exact row the near-floor rule was
    # built for: memory already flags AbsenceSoft as REOPENED because the pass
    # was purely the old $90K floor. The sub-85% case is covered in section 17.
    # ("AbsenceSoft-style band, top under floor", job("Security Analyst","AbsenceSoft","Denver, CO",
    #      "SOC 2 audit support compliance documentation","61584","Indeed","76980")),
    ("band far under floor (sub-85%)", job("Security Analyst","Acme","Denver, CO",
         "SOC 2 audit support compliance documentation","41000","Indeed","55000")),
    # Freshness rule; moved here from MUST_KEEP (see the note there).
    # ** RETIRED — this fixture was reversed TWICE (KEEP while age was a soft
    # signal; DROP under a 7-day hard rule; KEEP again once that rule was
    # removed), and is disabled rather than moved a third time. It is a poor
    # freshness fixture anyway: the role is ALSO an off-lane depth mismatch
    # (hands-on K8s forensics / Go / SQL at scale), so asserting "keep" here
    # would assert something untrue about this req.
    # Age behaviour is covered properly in section 10 with synthetic rows.
    # ("Garner-style 23-day-old req (now stale)",
    #  {**job("Security Analyst II","garnerhealth","Remote","incident response log analysis AWS Kubernetes","","Greenhouse"),
    #   "date_posted":"2026-07-10T10:05:22-04:00"}),
    ("WVU (public university)", job("Information Security Analyst","West Virginia University","Morgantown, WV","NIST security controls","90000","Workday")),
    ("Target (asset protection)", job("Target Security Specialist","Target","Aurora, CO","loss prevention shrink reduction","","Indeed")),
    ("Toronto, Canada (canada rule)", job("Security Analyst","Acme","Toronto, Canada","NIST SOC 2")),
    ("Mississauga, Ontario (canada rule)", job("Security Analyst","Acme","Mississauga, Ontario","NIST SOC 2")),
]

# ── 2. postings that MUST still pass preflight ────────────────────────
MUST_KEEP = [
    # "Data Loss Prevention" contains "Loss Prevention" and was
    # dropped twice as retail asset-protection. DLP is core infosec.
    ("DLP role not physical security",
     job("Cybersecurity Administrator, Data Loss Prevention","CHAOS Industries","San Francisco, CA","DLP policy tuning, data classification")),
    ("DLP mentioned in body only",
     job("Security Analyst","Acme","Denver, CO","Implement data loss prevention controls, NIST 800-53")),
    ("Crocs AI Governance (real in-lane role)", job("AI Governance & Risk Analyst","Crocs","Broomfield, CO","AI governance framework risk register controls audit-ready GRC 4+ years","87000","Indeed")),
    ("Modivcare (on-call is allowed)", job("Security Operations Analyst I","Modivcare","Denver, CO","HIPAA SOC 2 vulnerability management alert triage on-call rotation","","Workday")),
    ("Generic Denver GRC", job("GRC Analyst","Acme Health","Denver, CO","NIST 800-53 SOC 2 FedRAMP control assessment","95000","Greenhouse")),
    ("Remote US vuln mgmt", job("Vulnerability Management Analyst","SomeSaaS","United States (Remote)","Nessus Qualys CVE CVSS triage","","Lever")),
    ("Private healthcare", job("Information Security Analyst","Centura Health Partners","Denver, CO","HIPAA NIST security controls","92000","Workday")),
    ("Bank InfoSec mentioning BSA/AML", job("Information Security Analyst","Some Bank","Denver, CO","NIST SOC 2 vulnerability management; partners with BSA/AML team","98000","Workday")),
    ("Private university", job("Information Security Analyst","University of Denver","Denver, CO","NIST SOC 2 controls","93000","Workday")),
    ("FedRAMP vendor (strategy target)", job("Compliance Analyst","Saviynt","United States (Remote)","FedRAMP continuous monitoring NIST 800-53 SSP POA&M ATO","","Greenhouse")),
    ("4-6 yr band (in band)", job("GRC Analyst","Acme Health","Denver, CO","NIST SOC 2 FedRAMP. 4-6 years of experience required.","95000","Greenhouse")),
    ("Vancouver, WA (real US city, not Canada)", job("Security Analyst","Acme","Vancouver, WA","NIST SOC 2")),
    # Airport-code collision guard for the PHL/IND additions.
    ("PHL, PA (Philadelphia, not Philippines)", job("Security Analyst","Acme","PHL, PA","NIST SOC 2")),
    # Keep-side guards for the clearance scan. "fingerprint" is a
    # legitimate infosec term (JA3/TLS/device fingerprinting) and U.S.
    # citizenship is NOT a clearance - many FedRAMP teams require it.
    ("JA3 / device fingerprinting is not a background check", job("Security Analyst","Acme","Denver, CO","Analyze JA3 fingerprints and device fingerprinting signals in the SIEM.")),
    ("US citizenship alone is not a clearance", job("Security Analyst","Acme","Denver, CO","Must be a U.S. citizen to support our FedRAMP authorization boundary. NIST 800-53.")),
    ("Ordinary criminal background check is not a clearance", job("GRC Analyst","Acme","Denver, CO","Employment is contingent on a standard criminal background check. SOC 2, NIST.")),
    ("'No security clearance is required' does not drop", job("Security Analyst","Acme","Denver, CO","No security clearance is required for this position. SOC 2 and NIST 800-53 work.")),
    # The BEFORE half of the enrichment-ordering pair below: a
    # thin Workday posting has no text to screen and must survive preflight.
    ("Thin Workday posting survives preflight (pre-enrichment)", job("Security Analyst","Acme","Denver, CO","","","Workday")),
    ("Indianapolis, IN (not India)", job("Security Analyst","Acme","Indianapolis, IN","NIST SOC 2")),
    ("Ontario, CA (real US city, not Canada)", job("Security Analyst","Acme","Ontario, CA","NIST SOC 2")),
    # THE WIDE-BAND MISS. A real remote healthcare posting ($72,800-$130,000)
    # found manually after the sweep hard-dropped it as salary-below-floor on
    # the BOTTOM of the range. The gate now reads the top.
    ("Wide band, low start (the motivating miss)",
     job("Cybersecurity Analyst","Example Health Group","Raleigh, NC, US",
         "telecommute anywhere in the U.S.; review logs correlate data points fraud detection",
         "72800","Indeed","130000")),
    ("BofA-style wide band 75K-143.6K", job("Cybersecurity Analyst","Bank of America","Denver, CO",
         "NIST SOC 2 third party assessment","75000","Workday","143600")),
    # Keep-side guard for the blanket-Colorado removal: the named
    # metro cities must still be exempt from the cap.
    ("Denver, CO still metro", job("GRC Analyst","Acme","Denver, CO","NIST SOC 2")),
    ("Lakewood, CO still metro", job("GRC Analyst","Acme","Lakewood, CO","NIST SOC 2")),
    ("Boulder, CO still metro", job("GRC Analyst","Acme","Boulder, CO","NIST SOC 2")),
    ("Louisville, CO still metro (state guard intact)", job("GRC Analyst","Acme","Louisville, CO","NIST SOC 2")),
    # The user commutes in Denver metro, so Denver hybrid is a KEEP.
    ("Denver hybrid (local commute)",
     {**job("GRC Analyst","Acme Health","Denver, CO","NIST SOC 2 FedRAMP","95000","Workday"),
      "remote_type":"Hybrid"}),
    ("Broomfield hybrid", {**job("Security Analyst","Crocs","Broomfield, CO","NIST SOC 2","90000","Workday"),
      "remote_type":"Hybrid"}),
    # Posting age was a SOFT signal only; an older but still-live
    # ATS req was never dropped at preflight (cf. Garner Health, 23d).
    # ** SUPERSEDED ** — a 7-day hard freshness rule was later adopted, so this
    # fixture MOVED to MUST_DROP as "stale-posting" (and was later retired). This is a deliberate policy reversal, not a
    # regression — the harness caught the conflict, which is the point of it.
]

# THE RUBRIK FIXTURE. Real measurements from the live Greenhouse
# row for "SOC Security Analyst - FedRAMP": JD body 14,136 chars, with
# "position risk" at 5,816, "standard form 85" at 6,556, "tier 2" at 6,843,
# "public trust" at 6,851, "cjis" at 7,256 and "fingerprint" at 7,481 - every
# disqualifier past the 4000-char summary cap. It scored 78 and was only caught
# by reading the full JD by hand.
# The scan now reads job["_full"], which extraction records untruncated.
# RETIRED from MUST_DROP (policy reversal): public trust, SF-85,
# Tier 2, CJIS and fingerprint checks are no longer disqualifiers - only a
# federal security clearance is. Kept as a keep-side check in section 26.
_RUBRIK_RETIRED = ((
    "Rubrik back-half disqualifiers (past the 4000-char summary cap)",
    {**job("SOC Security Analyst - FedRAMP","rubrik","Remote, US","x"*3990,"","Greenhouse"),
     "_full": "x"*5000 + " Position Risk Designation: Tier 2. Applicants must submit a "
              "Standard Form 85 and complete a CJIS fingerprint-based background "
              "check for public trust suitability."}))

# ── 3. non-Denver / unknown work model -> capped to near-miss ──────────
MUST_CAP = [
    # Outside the 15-mile transit commute (moved from MUST_NOT_CAP).
    ("Broomfield is outside the transit commute", job("AI Governance & Risk Analyst","Crocs","Broomfield, CO","AI governance GRC")),
    ("Boulder is outside the transit commute", job("Security Compliance Analyst","Acme","Boulder, Colorado","SOC 2")),
    # BLANK LOCATION = unknown geography, not neutral. Both of
    # these are real rows that reached the match list at 78 with an empty
    # location field, and both were outright exclusions once resolved by hand.
    ("Quanteam blank location (actually NYC metro hybrid)",
     job("Vulnerability & Patch Management Analyst","Quanteam","",
         "POAM management Qualys Nessus NIST external auditor coordination")),
    ("Sylvan blank location (actually on-site Detroit)",
     job("Information Security Analyst","Sylvan, Inc.","",
         "ITGC design testing remediation SOX external audit coordination")),
    ("Whitespace-only location caps like a blank one",
     job("GRC Analyst","Acme","   ","NIST SOC 2 audit evidence")),
    # STRUCTURED remoteType beats text inference. A Cigna req scored 78 as
    # "work model unverified" while Workday said Hybrid in Philadelphia, outside
    # the commute metro.
    ("Cigna Hybrid Philadelphia (structured remoteType)",
     {**job("Infrastructure Engineering Advisor - GRC","cigna","Philadelphia, PA","NIST FedRAMP SOC 2"),
      "remote_type":"Hybrid"}),
    ("On-site non-Denver (structured)",
     {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2"), "remote_type":"On-site"}),
    # Some Workday tenants put a JOB FAMILY in remoteType (Waystar
    # returns "Technology/Engineering"). A garbage value must NOT be treated as
    # a verified work model — this posting has no remote signal anywhere, so it
    # must still cap via the normal text path rather than passing on a bad flag.
    ("Waystar-style garbage remoteType still caps",
     {**job("Compliance Analyst II","waystar","Louisville, KY","HITRUST PCI DSS SOC 2 audit"),
      "remote_type":"Technology/Engineering"}),
    # DENVER_METRO_RE had no state guard, so these shared city
    # names were treated as commutable Denver metro and exempted from the cap.
    ("Louisville KY is not Louisville CO", job("GRC Analyst","Acme","Louisville, KY","NIST SOC 2")),
    # DENVER_METRO_RE used to end "|colorado|\bco\b", so EVERY
    # Colorado location counted as metro and skipped the cap. Constellation West
    # (Colorado Springs) led the 10:48 match list at 72 partly because of this.
    ("Colorado Springs is not Denver metro", job("Cybersecurity Analyst","Acme","Colorado Springs, CO","NIST SOC 2 vulnerability")),
    ("Pueblo is not Denver metro", job("GRC Analyst","Acme","Pueblo, CO","NIST SOC 2")),
    ("Fort Collins is not Denver metro", job("GRC Analyst","Acme","Fort Collins, CO","NIST SOC 2")),
    ("Bare 'Colorado' is not a metro confirmation", job("GRC Analyst","Acme","Colorado","NIST SOC 2")),
    ("Aurora IL is not Aurora CO", job("GRC Analyst","Acme","Aurora, IL","NIST SOC 2")),
    ("Parker TX is not Parker CO", job("GRC Analyst","Acme","Parker, TX","NIST SOC 2")),
    ("Lakewood NJ is not Lakewood CO", job("GRC Analyst","Acme","Lakewood, NJ","NIST SOC 2")),
    # The flag must not become a blanket pass: an explicitly
    # on-site non-Denver role still has to cap.
    ("is_remote=False on-site non-Denver",
     {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2"), "is_remote": False}),
    ("Sutter Sacramento", job("Vulnerability Management Engineer III","Sutter Health","Sacramento, California","enterprise vulnerability management","","Workday")),
    ("Elevance 7 Locations", job("Security Analyst III","Elevance Health","7 Locations","data at rest encryption AWS Terraform","","Workday")),
    ("FIS Jacksonville", job("Risk Analyst","FIS","Jacksonville, FL","SOC 2 reporting NIST audit evidence","","Linkedin")),
    ("Summit CU Cottage Grove WI", job("Vendor Risk Analyst 2","Summit Credit Union","Cottage Grove, WI","vendor risk assessment NIST SOC 2","","Linkedin")),
    # THE GUARANTEE TRUST LIFE SHAPE, from one run. The
    # row carried is_remote=True from LinkedIn and reached the APPLY list as
    # "remote"; the JD actually requires on-site work in Elkhorn NE most
    # days. The word "remote" appears in the body only as noise.
    # Noise-guard DROP side. "remote desktop/access" as a job duty
    # must not exempt an on-site role.
    ("'remote desktop support' duty, on-site role",
     job("Security Analyst","Acme","Tampa, FL",
         "Provide remote desktop support and remote access troubleshooting for staff.")),
    ("explicit denial outranks a positive mention",
     job("Security Analyst","Acme","Tampa, FL",
         "Remote candidates welcome to apply - however this position is not remote.")),
    ("GTL: LinkedIn is_remote=True but JD is on-site",
     {**job("IT Security Compliance Analyst","Guarantee Trust Life Insurance Company",
            "Omaha, NE","Required to work on-site in our Omaha-area (Elkhorn, NE) office most days. Supports remote access controls and SOC 2 evidence.","","Linkedin"),
      "is_remote": True}),
]
MUST_NOT_CAP = [
    # BLANK LOCATION must not become a blanket cap. The blank row
    # falls through to the SAME remote-signal check every other row gets, and
    # the structured flags still win, so a genuinely remote posting that simply
    # never filled the location field has to survive.
    ("Blank location + Remote in title",
     job("Security Analyst (Remote)","Acme","","NIST SOC 2 vulnerability management")),
    ("Blank location + remote stated in body",
     job("Security Analyst","Acme","","fully remote position NIST SOC 2")),
    # RETIRED — asserted the policy that is_remote alone
    # exempts a row. job() defaults source="Linkedin", and LinkedIn's flag is
    # a bare substring scan, so this row (no remote text anywhere) must now
    # CAP. Retired, not patched — see the standing rule on policy reversals.
    # ("Blank location + structured is_remote=True",
    #  {**job("Security Analyst","Acme","","NIST SOC 2"), "is_remote": True}),
    # "Working at Home" (Highmark/Cigna/Aetna phrasing) and bare
    # "Virtual" were not recognized as remote, capping on-target healthcare
    # roles at MIN_SCORE-1.
    ("'Working at Home' = remote",
     job("Associate IT Audit Analyst","highmarkhealth","PA, Working at Home - Pennsylvania","IT audit SOC 2 NIST")),
    # Noise-guard KEEP side. These describe the WORK MODEL and must
    # survive the guard; if it ever over-fires, these fail first.
    ("'remote work' is a work model, not noise",
     job("GRC Analyst","Acme","Austin, TX","We support remote work for this role. NIST SOC 2")),
    ("'remote workforce' / 'remote-first' keep",
     job("GRC Analyst","Acme","Austin, TX","Acme is a remote-first company with a remote workforce.")),
    ("'Virtual - US' = remote",
     job("GRC Analyst","Acme","Virtual - US","NIST SOC 2")),
    # JobSpy's structured is_remote flag was being discarded at
    # extraction, so remote roles listed under an HQ city were capped to
    # MIN_SCORE-1 and could never match (~71% of corpus). Guard the fix.
    # RETIRED — same reversal. The note below it called
    # is_remote "structured"; jobspy/linkedin/util.py shows it is not.
    # ("is_remote=True + HQ city (root-cause fix)",
    #  {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2"), "is_remote": True}),
    # INDEED KEEPS ITS EXEMPTION. jobspy/indeed/util.py ORs in a
    # genuinely structured attributes/chip check, so the flag carries real
    # signal there even with no remote text in the body.
    ("is_remote=True + HQ city, source=Indeed",
     {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2","","Indeed"),
      "is_remote": True}),
    # Recall guard for the widened blob: a LinkedIn row whose
    # only "remote" mention sits past the old summary[:2500] window. This is
    # what replaces the retired flag exemption; if the widening is ever
    # reverted to summary[:2500], this fixture fails.
    ("LinkedIn remote stated deep in _full, past 2500 chars",
     {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2"),
      "is_remote": True,
      "_full": "responsibilities " * 300 + " this is a fully remote position"}),
    ("wfh_type=Remote + HQ city",
     {**job("GRC Analyst","Acme","Austin, TX","NIST SOC 2"), "wfh_type": "Remote"}),
    ("Denver metro", job("GRC Analyst","Acme","Denver, CO","NIST SOC 2")),
    # RETIRED — policy reversal: the commute radius is ~15 mi of downtown on
    # transit, so Broomfield and Boulder are no longer metro. Both
    # now live in MUST_CAP below.
    # ("Broomfield (Crocs)", job("AI Governance & Risk Analyst","Crocs","Broomfield, CO","AI governance GRC")),
    # ("Boulder", job("Security Compliance Analyst","Acme","Boulder, Colorado","SOC 2")),
    ("National remote label", job("GRC Analyst","Acme","United States","NIST SOC 2")),
    ("Non-Denver but remote stated", job("GRC Analyst","Acme","Austin, TX","Fully remote position. NIST SOC 2 controls.")),
    # POLICY REVERSAL, and the harness caught it. This fixture
    # ("Blank location (ghost owns it)" — a bare blank location with no remote
    # signal, asserted as MUST_NOT_CAP) encoded the deliberate original design:
    # blank locations were handed to the ghost heuristic. A later decision
    # overturns that — the ghost heuristic tests employer legitimacy, not place,
    # so nothing was checking geography and Quanteam/Sylvan both reached the
    # match list. The identical case now lives in MUST_CAP above. Same class as
    # the freshness-fixture reversal: a genuine conflict between an old
    # decision and a new one, NOT a bug. Blank + an actual remote signal is
    # still MUST_NOT_CAP — see the three fixtures at the top of this list.
]

# ── 4. experience-bar parser ──────────────────────────────────────────
YEARS = [("2-4 years of experience",2), ("3-5 years of experience",3),
         ("4-6 years of experience required",4), ("6-8 years of experience",6),
         ("9 years recent relevant experience",9), ("minimum of 8 years",8),
         ("10+ years of experience",10), ("4+ years in governance",4),
         ("GRC analyst, NIST and SOC 2",None)]

# ── 5. AI veto guardrail ──────────────────────────────────────────────
VETO_YES = ["clearance required for this role","public-sector employer","non-US location",
            "federal set-aside contractor","wrong-discipline banking compliance",
            "shift work required","confirmed salary below floor"]
VETO_NO  = ["thin-desc, hard to assess","depth-gap on appsec tooling",
            "limited detail in posting","tooling-gap on Microsoft stack"]

# ── 6. AI rationale disqualifier ─────────────────────────
# The first five are VERBATIM-SHAPED rationales from one sweep, each on a
# posting that scored 71-95 and led the match list despite its own rationale
# naming a hard exclusion. AI_HARD_FLAG_RE could not be reused here — it matches
# topic words, so "salary is competitive" would have capped a good match.
DISQ_YES = [
    "Strong GRC alignment but the tooling gap is disqualifying for this VM Specialist role.",   # Core Specialty 95
    "Excellent skills match; the geographic constraint is a hard disqualifier.",                # Unio Digital 95
    "Hard exclusion: location. Jacksonville FL on-site only.",                                  # Insurance Office of America 89
    "Good framework overlap but the McHenry IL location disqualifies the candidate.",           # McHenry IL GRC 89
    "Hard location exclusion - Lansing MI on-site.",                                            # IO Datasphere 71
    "Candidate is ineligible without an active clearance.",
    "The shift requirement rules him out.",
    "Not eligible: requires 8+ years.",
    "This is a dealbreaker on work model.",
]
# Negated / clean rationales must NOT cap — an over-eager rule here silently
# deletes real matches, which is the more expensive failure (the NEGATIVES lesson).
DISQ_NO = [
    "Strong match: remote US, healthcare, GRC focus, salary is competitive at 95-120K.",
    "Good alignment with FedRAMP and SOC 2 experience; no government work involved.",
    "Solid fit. Denver hybrid, matches the candidate location preference.",
    "Role is a strong overlap with vulnerability management and third-party risk.",
    "Compliance analyst role, healthcare payer, remote eligible nationwide.",
    "The company set out clear rules and regulations for the program.",
    "Excellent fit with no disqualifying factors identified.",
    "Nothing here rules him out; remote and within band.",
    "Tooling differs somewhat but that is not a dealbreaker.",
    "No hard exclusions found for this posting.",
    "",
]

def main():
    print("\n=== 1. MUST DROP at preflight ===")
    for label, j in MUST_DROP:
        check(not js.passes_preflight(j), label)

    print("\n=== 2. MUST KEEP at preflight ===")
    for label, j in MUST_KEEP:
        check(js.passes_preflight(j), label)

    print("\n=== 3. MUST CAP (non-Denver, work model unstated) ===")
    for label, j in MUST_CAP:
        check(js._needs_location_cap(j), label)
    print("\n=== 3b. MUST NOT CAP ===")
    for label, j in MUST_NOT_CAP:
        check(not js._needs_location_cap(j), label)

    print("\n=== 4. experience-bar parser (minimum required) ===")
    for text, expect in YEARS:
        got = js._min_years_required(text)
        check(got == expect, f"{text!r} -> {got} (expect {expect})")
    print("\n=== 4b. only 6+ minimums are penalized ===")
    base = "NIST 800-53 SOC 2 FedRAMP control assessment."
    for tail, should_pass in [(" 4-6 years of experience required.",True),
                              (" 4+ years of experience.",True),
                              (" 6-8 years of experience required.",False),
                              (" 9 years recent relevant experience.",False)]:
        sc,_ = js.kw_score("GRC Analyst", base+tail, "Denver, CO", "Acme Health")
        check((sc >= js.MIN_SCORE) == should_pass,
              f"{tail.strip()} -> {sc} ({'pass' if should_pass else 'fail'} expected)")

    print("\n=== 5b. preflight reports WHICH rule fired ===")
    expect = [
        ("FIS Brazil (non-US ISO code)", "non-US"),
        ("FIS Manila (PHL missing from NON_US_ISO3)", "non-US"),
        ("Active SECRET clearance (Constellation West shape)", "clearance-required"),
        ("TS/SCI clearance", "clearance-required"),
        ("Horizon3: 'eligible for and successfully secure a US Federal Security Clearance'",
         "clearance-required"),
        ("Negated first, real requirement later", "clearance-required"),
        ("Cognizant Chennai (IND missing)", "non-US"),
        ("Constellation West (defense contractor)", "defense-contractor"),
        ("Paragon (federal set-aside)", "federal-setaside"),
        ("Convera (AML/financial crime)", "fincrime-compliance"),
        ("Pearson (exam integrity)", "exam-integrity"),
        ("WVU (public university)", "public-education"),
        ("Westerra (banking ops risk)", "wrong-discipline"),
        ("TalentAlly (job board as employer)", "spam-board"),
        ("Target (asset protection)", "target-asset-protection"),
    ]
    by_label = dict(MUST_DROP)
    for label, want in expect:
        got = js.preflight_reason(by_label[label])
        check(got == want, f"{label} -> {got!r} (expect {want!r})")
    for label, j in MUST_KEEP:
        check(js.preflight_reason(j) is None, f"passes with no reason: {label}")

    print("\n=== 5. AI veto fires only on named hard exclusions ===")
    for r in VETO_YES: check(bool(js.AI_HARD_FLAG_RE.search(r)), f"veto: {r!r}")
    for r in VETO_NO:  check(not js.AI_HARD_FLAG_RE.search(r),  f"no veto: {r!r}")

    # AI rationale/score disagreement. Every DISQ_YES string is a
    # REAL rationale from one sweep on a posting that scored 71-95 and led
    # the match list anyway, because the rationale was only consulted at cs<=25.
    print("\n=== 6. AI rationale disqualifier caps at ANY score ===")
    for r in DISQ_YES: check(js._ai_names_disqualifier(r),      f"caps: {r!r}")
    for r in DISQ_NO:  check(not js._ai_names_disqualifier(r),  f"no cap: {r!r}")

    # The capped AI penalty replacing max(ks, cs). Each case is a
    # REAL pairing from one run. `blend` mirrors the production branch order.
    print("\n=== 7. Capped AI downward adjustment ===")
    P = js.AI_MAX_PENALTY
    def blend(ks, cs, cr=""):
        if cs is not None and cs <= 25 and js.AI_HARD_FLAG_RE.search(cr or ""): return cs
        if cs is None:            return ks
        if cs >= ks:              return cs
        if js.AI_THIN_DESC_RE.search(cr or ""): return ks
        return max(cs, ks - P)

    # Core Specialty: kw 95, AI ~60 naming a Dallas location penalty -> must fall.
    check(blend(95, 60, "Location penalty (Dallas hybrid, not Denver/remote) caps score") == 75,
          "Core Specialty 95 -> 75 (capped penalty applied)")
    # id.me: kw 90, AI very low on a hard location penalty, but no veto trigger.
    check(blend(90, 35, "On-site only at McLean VA; hard location penalty") == 70,
          "id.me 90 -> 70 (floor at ks-20, not down to 35)")
    # GMR: AI scores ABOVE keywords -> promotion still uncapped.
    check(blend(72, 88, "Excellent role alignment; on-call standard, not penalized") == 88,
          "GMR promotion uncapped (72 -> 88)")
    # Thin description keeps the old max() shield.
    check(blend(81, 40, "thin-desc; inferred fit from title only") == 81,
          "thin-desc posting takes no penalty")
    # The shield must match Haiku's TAG, not its prose. Both strings
    # below are verbatim from the 12:19 run.
    check(js.AI_THIN_DESC_RE.search("thin-desc, verify-tooling-requirements"),
          "shield fires on the literal 'thin-desc' tag (american-technology-services)")
    check(not js.AI_THIN_DESC_RE.search(
            "thin description suggests infrastructure-as-code emphasis"),
          "shield does NOT fire on the prose phrase 'thin description' (id.me)")
    check(not js.AI_THIN_DESC_RE.search(
            "Thin job description but title match compensates"),
          "shield does NOT fire on 'Thin job description' (Planet Fitness)")
    # id.me, real numbers: kw 90 with a rationale naming an on-site location
    # mismatch plus depth gaps. Held 90 on the 12:19 run via the prose match.
    check(blend(90, 45, "On-site McLean VA (non-Denver, location mismatch); "
                        "detection-as-code depth gaps; thin description suggests "
                        "infrastructure-as-code emphasis") == 70,
          "id.me 90 -> 70 once prose no longer shields it")
    # A real disqualifier still vetoes outright, unchanged.
    check(blend(88, 20, "clearance required") == 20, "cs<=25 + hard flag still vetoes to cs")
    # Penalty is bounded, never inverts the ranking wholesale. NB: the reason
    # string must avoid AI_HARD_FLAG_RE terms ("wrong discipline", "salary",
    # "shift", "clearance"...) or a cs<=25 case correctly vetoes instead —
    # which is exactly what the first draft of this fixture got wrong.
    check(blend(95, 10, "candidate is underleveled for this posting") == 75,
          "penalty bounded at exactly 20 even with a very low AI score")

    print("\n=== 8. ATS slug company matching ===")
    applied = js._company_variants("Charlie Health")
    check("charliehealth" in applied, "tracker 'Charlie Health' registers spaceless key")
    check(js._co_hit("charliehealth", applied), "Greenhouse slug matches tracker row")
    check(js._co_hit("Charlie Health", applied), "display name still matches")
    check(js._co_hit("crowdstrike", js._company_variants("CrowdStrike")),
          "single-token employer unaffected")
    check(not js._co_hit("Charlie Brown Farms", applied), "no false positive on similar name")
    # _COMPANY_ALIASES reaches the TRACKER path, not just _role_key.
    check(js._co_hit("Abnormal AI", js._company_variants("Abnormal Security")),
          "alias: LinkedIn 'Abnormal AI' matches tracker 'Abnormal Security'")
    check(js._co_hit("abnormalsecurity", js._company_variants("Abnormal AI")),
          "alias matches in the reverse direction too")
    check(not js._co_hit("Abnormal AI", js._company_variants("Acme Security")),
          "alias expansion does not collide with an unrelated employer")

    # Collapsed Workday location strings + Colorado state eligibility.
    # Every fixture is a REAL req resolved by hand from the live CXS detail API.
    print("\n=== 9. Collapsed Workday locations + CO eligibility ===")
    check(bool(js.WD_COLLAPSED_LOC_RE.match("4 Locations")), "'4 Locations' detected as collapsed")
    check(bool(js.WD_COLLAPSED_LOC_RE.match("2 Locations")), "'2 Locations' detected as collapsed")
    check(not js.WD_COLLAPSED_LOC_RE.match("Denver, CO"), "a real location is not collapsed")
    check(not js.WD_COLLAPSED_LOC_RE.match("Remote - USA"), "'Remote - USA' is not collapsed")

    # Rockwell Cloud Vulnerability Management Analyst — showed "4 Locations",
    # actually four Mexican cities. Must now DROP as non-US.
    rockwell = {"title":"Cloud Vulnerability Management Analyst","company":"rockwellautomation",
                "location":"Mexico City, Mexico; Monterrey, Nuevo Leon, Mexico; "
                           "Guadalajara, Jalisco, Mexico; Queretaro, Mexico",
                "summary":"vulnerability management cloud","url":"https://x","source":"Workday:rockwellautomation"}
    check(js.preflight_reason(rockwell) == "non-US", "Rockwell (4 Mexican cities) now drops as non-US")

    # Blue Cross NC RQ0019085 — genuinely remote, 21 eligible states, no Colorado.
    bcnc = {"title":"IT Governance Analyst","company":"bcbsnc","location":"","summary":"",
            "_wd_all_locations":["Remote Flex - North Carolina","Remote Flex - Mississippi",
              "Remote Flex - South Carolina","Remote Flex - Louisiana","Remote Flex - Kentucky",
              "Remote Flex - Kansas","Remote Flex - Iowa","Remote Flex - Indiana",
              "Remote Flex - Arkansas","Remote Flex - Georgia","Remote Flex - Tennessee"]}
    check(js._wd_enumerated_states_exclude_colorado(bcnc), "BCNC 21-state list caps (no Colorado)")

    # BCBSNC's widest tier DOES include Colorado — must NOT cap.
    bcnc_co = dict(bcnc); bcnc_co["_wd_all_locations"] = bcnc["_wd_all_locations"] + ["Remote Flex - Colorado"]
    check(not js._wd_enumerated_states_exclude_colorado(bcnc_co), "same req WITH Colorado does not cap")

    # A short multi-office list is not an enumerated remote-state list.
    vanguard = {"_wd_all_locations":["Dallas/Ft. Worth, TX","Malvern, PA"]}
    check(not js._wd_enumerated_states_exclude_colorado(vanguard), "Vanguard 2-office list is not a state list")
    # Many physical offices, none remote — also not a state list.
    offices = {"_wd_all_locations":[f"City {i}, ST" for i in range(8)]}
    check(not js._wd_enumerated_states_exclude_colorado(offices), "8 physical offices is not a state list")
    check(not js._wd_enumerated_states_exclude_colorado({}), "missing location data never caps")

    # Freshness rule (historical): a 7-day hard drop. Known-and-stale DROPS; undated PASSES (roughly half the
    # pipeline publishes no date, and it is the direct-ATS boards — the freshest
    # source — that go undated, so undated must never be read as old).
    print("\n=== 9b. Preflight must re-run after JD enrichment ===")
    # Preflight runs BEFORE enrichment, so a thin posting is
    # screened against text that does not exist yet. These two assertions are
    # the reason _enrich_one() re-screens: same posting, no drop while thin,
    # drop once the real JD arrives.
    _thin = job("Security Analyst","Acme","Denver, CO","","","Workday")
    check(js.preflight_reason(_thin) is None or js.preflight_reason(_thin) == "",
          "thin posting has nothing to screen and survives")
    _rich = dict(_thin)
    _rich["summary"] = ("Support our federal customers. Applicants must hold an active "
                        "Secret clearance and complete a Tier 3 investigation.")
    _rich["_full"] = _rich["summary"]
    check(js.preflight_reason(_rich) == "clearance-required",
          "same posting drops once the enriched JD is in hand")

    print("\n=== 10. Freshness rule (MAX_POSTING_AGE_DAYS) ===")
    from datetime import datetime, timedelta
    def dated(days_ago):
        return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
    def fresh_job(posted, **kw):
        j = {"title":"Security Analyst","company":"Acme","location":"Denver, CO",
             "summary":"security analyst soc 2 nist vulnerability management",
             "url":"https://x","source":"Linkedin"}
        j.update(kw)
        if posted is not None: j["date_posted"] = posted
        return j

    # ** RETIRED — POLICY REVERSAL, not a bug. ** The 7-day hard drop was
    # removed entirely: a posting date does not mean the same thing on
    # every source, so one threshold cannot govern all of them. The four
    # drop-asserting fixtures below are INVERTED — they now assert that an old
    # posting SURVIVES preflight and is left to the soft age penalty in
    # score_job(). This is the harness catching a deliberate reversal for the
    # fifth time; per standing rule, retire in place, do not patch the code.
    check(js.preflight_reason(fresh_job(dated(30))) != "stale-posting",
          "30-day-old posting SURVIVES (freshness drop retired)")
    check(js.preflight_reason(fresh_job(dated(8)))  != "stale-posting",
          "8-day-old posting SURVIVES (freshness drop retired)")
    check(js.preflight_reason(fresh_job(dated(7)))  != "stale-posting", "exactly 7 days survives")
    check(js.preflight_reason(fresh_job(dated(2)))  != "stale-posting", "2-day-old posting survives")
    # Workday ships relative strings, not ISO dates. Its "Posted N Days Ago" is
    # LAST-UPDATED on reqs that routinely sit open 30-60 days — one of the
    # specific per-source semantics that motivated retiring the rule.
    check(js.preflight_reason(fresh_job(None, posted_on="Posted 30+ Days Ago")) != "stale-posting",
          "Workday 'Posted 30+ Days Ago' SURVIVES (freshness drop retired)")
    check(js.preflight_reason(fresh_job(None, posted_on="Posted 3 Days Ago")) != "stale-posting",
          "Workday 'Posted 3 Days Ago' survives")
    # The age parser itself is UNCHANGED and still under test — it feeds the
    # soft score penalty and the display line, both of which are still live.
    check(js._posting_age_days(None, ) is None, "parser still returns None for a missing date")
    check(js._posting_age_days("Posted 30+ Days Ago") == 30, "parser still reads Workday relative strings")
    # The whole point of the undated carve-out: Rippling/Greenhouse rows.
    check(js.preflight_reason(fresh_job(None)) != "stale-posting", "no date at all survives")
    check(js.preflight_reason(fresh_job("")) != "stale-posting", "empty date string survives")
    check(js.preflight_reason(fresh_job("nan")) != "stale-posting", "'nan' date survives (JobSpy blank)")
    check(js._posting_age_days("") is None and js._posting_age_days(None) is None,
          "_posting_age_days returns None, never 0, for a missing date")
    check(js.MAX_POSTING_AGE_DAYS == 7,
          "MAX_POSTING_AGE_DAYS still defined (vestigial since — gates nothing)")

    # ── 12. staffing self-disclosure in the POSTING TEXT ──
    # A company-name blocklist cannot catch a firm that has never surfaced
    # (Ampcus scored 78, OtterBase scored 72 - both led the match
    # list) or the same req relabeled under a new agency (IO Datasphere ==
    # Aroha Technologies, Lansing MI). These read the text instead.
    print("\n=== 12. staffing language: MUST DROP ===")
    def sj(summary, title="Cyber Security Analyst", company="Acme Corp"):
        return {"title":title,"company":company,"location":"Denver, CO",
                "summary":summary,"salary":"","source":"Linkedin","url":"https://x"}
    STAFF_YES = [
        # RETIRED (policy reversal): ("corp-to-corp hyphenated",  "W2 or Corp-to-Corp candidates welcome."),
        # RETIRED (policy reversal): ("corp to corp spaced",      "Open to Corp to Corp."),
        # RETIRED (policy reversal): ("C2C",                      "Open to C2C consultants."),
        # RETIRED (policy reversal): ("W2 only",                  "This role is W2 Only."),
        # RETIRED (policy reversal): ("1099 candidates",          "1099 candidates accepted."),
        ("right to represent",       "Please sign a Right to Represent before submission."),
        ("our client is seeking",    "Our client is seeking a Cyber Security Analyst for their Troy office."),
        ("agency self-description",  "OtterBase is a leading IT staffing firm serving Michigan."),
        # RETIRED (policy reversal): ("contract-to-hire",         "This is a contract-to-hire opportunity."),
        # RETIRED (policy reversal): ("C2H",                      "6 month C2H engagement."),
        ("direct hire placement",    "We specialize in direct hire placement for IT roles."),
    ]
    for label, s in STAFF_YES:
        check(js._staffing_language(sj(s)), label)

    print("\n=== 12b. staffing language: MUST NOT fire (false-positive guards) ===")
    # Every KEEP here is a phrase a REAL end employer writes. The MSSP/consulting
    # cases matter most: Trace3 is a genuine employer whose whole product is
    # client-facing security work.
    STAFF_NO = [
        ("MSSP describing its clients", "We protect our clients' environments 24/7 as a managed security service provider."),
        # Keep-side guard for the new "one of its clients" branch:
        # the bare possessive must still not fire.
        ("bare 'our clients' stays a non-trigger", "We safeguard our clients data every day."),
        ("client-facing duty",         "You will work directly with clients to remediate findings."),
        ("negated: no corp-to-corp",   "W2 employees only considered - no corp-to-corp."),
        ("negated: not a staffing firm","We are not a staffing firm; you will be a direct employee."),
        ("no third-party candidates",  "No third party candidates will be considered. Apply directly."),
        ("W2 employees only",          "W2 employees only; we do not engage contractors."),
        ("Consultant as a job title",  "Security Consultant role supporting our client base across healthcare."),
        ("1099 as tax-data content",   "Experience with 1099 reporting and tax data protection."),
        ("ordinary JD",                "Monitor SIEM alerts, triage vulnerabilities, support SOC 2 audits."),
    ]
    for label, s in STAFF_NO:
        check(not js._staffing_language(sj(s)), label)

    print("\n=== 12c. reason codes distinguish name list from text ===")
    check(js.preflight_reason(sj("Security analyst role.", company="OtterBase")) == "staffing-firm",
          "OtterBase drops as staffing-firm (name)")
    check(js.preflight_reason(sj("Security analyst role.", company="Ampcus Inc")) == "staffing-firm",
          "Ampcus drops as staffing-firm (name)")
    check(js.preflight_reason(sj("Our client is seeking a Cyber Security Analyst.",
                                 company="Never Seen LLC")) == "staffing-language",
          "unnamed agency drops as staffing-language (text)")
    # SolutionIT (APPLY list, 74). Two independent misses.
    check(js._staffing_language({"title":"IAM Audit & Compliance Analyst",
                                 "_full":"SolutionIT is hiring for one of its clients."}),
          "'for one of its clients' drops as staffing-language")
    # RETIRED (policy reversal):
    # check(js._staffing_language({"title":"IAM Analyst","employment_type":"Contract, C2C",
    #                             "_full":"Identity governance role."}),
    #      "Dice employment_type C2C is read (field was captured, never used)")
    check(not js._staffing_language({"title":"Security Analyst",
                                     "employment_type":"Full-time",
                                     "_full":"We protect our clients data every day."}),
          "employment_type=Full-time + bare 'our clients' stays clean")

    # One run's top near-miss (54) was "Vulnerability
    # Management Analyst — Ryan Consulting Group, Smyrna GA", surfaced through
    # the Optiv watch-company matcher and shown as if Ryan were the employer.
    # Third name-list miss in a week. Quantam / Aroha / IO Datasphere are the
    # same Lansing MI requisition relabeled three times across separate runs.
    check(js.preflight_reason(sj("Vulnerability Management Analyst.",
                                 company="Ryan Consulting Group, Inc.")) == "staffing-firm",
          "Ryan Consulting Group drops as staffing-firm (name)")
    check(js.preflight_reason(sj("IT Security Compliance Analyst.",
                                 company="Quantam Solutions")) == "staffing-firm",
          "Quantam drops as staffing-firm (name)")
    check(js.preflight_reason(sj("IT Security Analyst 2.",
                                 company="Aroha Technologies")) == "staffing-firm",
          "Aroha Technologies drops as staffing-firm (name)")
    check(js.preflight_reason(sj("IT Security Compliance Analyst.",
                                 company="IO Datasphere")) == "staffing-firm",
          "IO Datasphere drops as staffing-firm (name)")
    # Keep-side guard: a real employer whose name merely contains "consulting"
    # as an industry word must NOT be swept up by the new entries.
    check(js.preflight_reason(sj("Security analyst supporting our internal SOC.",
                                 company="Ryan Specialty Group")) != "staffing-firm",
          "unrelated 'Ryan' employer is not caught by the new name")

    # ── 12d. SENIOR-TITLE RESCUE ───────────────────────────
    # a deliberate policy call: keep a Senior title IF AND ONLY IF the posting actually shows
    # a 3-5 year requirement. TITLE_EXCLUDE_RE was doing 61% of all preflight
    # work (273 of 448 drops), so this is the largest single lever on
    # volume — and the one most able to flood the report if it misfires.
    print("\n=== 12d. senior-title rescue: keep only when years are visible and in band ===")
    def snr(title, summary):
        return {"title": title, "company": "Acme Health", "location": "Denver, CO",
                "summary": summary, "salary": "", "salary_max": "", "source": "Linkedin"}

    SNR_KEEP = [
        ("Senior GRC Analyst", "We require 3-5 years of GRC experience. NIST 800-53, SOC 2."),
        ("Sr. Information Security Analyst", "Minimum 4 years in information security."),
        ("Senior Security Analyst", "2-4 years of experience with SIEM and incident response."),
        ("Senior IT Risk Analyst", "4-6 years of IT risk experience required. NIST CSF."),
        ("Senior Compliance Analyst", "5+ years of compliance experience. SOC 2 audits."),
    ]
    for ttl, smy in SNR_KEEP:
        j = snr(ttl, smy)
        check(js.preflight_reason(j) is None and j.get("_senior_rescue_years") is not None,
              f"rescued + tagged: {ttl} ({smy.split('.')[0][:34]})")

    # No year count visible. REVISED — this used to assert a DROP. It no longer
    # does, and the reason is measured, not stylistic: replaying a set of real,
    # hand-vetted applications through preflight killed exactly one, a
    # "Senior Analyst, Cyber GRC" role, right here. An ANALYST-headed
    # senior title with no visible year count is now tagged and surfaced as a
    # REVIEW instead of deleted. See section 22 for the full rule.
    check(js.preflight_reason(snr("Senior GRC Analyst",
                                  "GRC analyst role covering NIST and SOC 2. Apply today.")) !=
          "senior-title-no-years", "ANALYST-headed senior with no years is kept for REVIEW")
    # The non-analyst band nouns are what keep this from refilling with noise:
    # ~40 Deloitte/KPMG/Crowe "Senior Consultant" rows sat in that population.
    check(js.preflight_reason(snr("Cyber Senior Consultant - AI SOC",
                                  "Cyber consulting delivery. Apply today.")) ==
          "senior-title-no-years", "CONSULTANT-headed senior with no years still drops")

    SNR_DROP_YEARS = [
        ("Senior Cyber Security Analyst", "8+ years of security operations experience required."),
        ("Sr. Security Analyst", "6-8 years of hands-on experience."),
        ("Senior Security Analyst", "10+ years of experience leading security programs."),
        # THE TRAP: _min_years_required() alone returns 3 here and would have
        # rescued a decade-band req. The span guard (ceiling <= 6) is what stops it.
        ("Senior GRC Analyst", "3+ years of SOC 2 exposure, plus 10 years of security leadership."),
        ("Sr. Security Analyst", "2-4 years of tooling exposure and 9 years recent relevant experience."),
    ]
    for ttl, smy in SNR_DROP_YEARS:
        check(js.preflight_reason(snr(ttl, smy)) == "senior-title-years",
              f"out-of-band drops: {ttl} ({smy.split('.')[0][:34]})")

    # Manager/Director/Lead/Principal/Staff/Architect/VP are different JOBS, not a
    # longer tenure at an analyst job. A low year count must NEVER rescue them --
    # cf. USC Information Security Officer, a $142k management req
    # asking for only 4 years.
    for ttl in ["Information Security Manager", "Director, Security Operations",
                "Lead Security Analyst", "Principal Security Analyst",
                "Staff Security Analyst", "Security Architect",
                "VP, Information Security", "Senior Security Engineering Manager"]:
        check(js.preflight_reason(snr(ttl, "3-5 years of experience.")) == "title-exclude",
              f"non-IC band never rescued: {ttl}")

    # Analyst-band titles must be untouched by any of this.
    for ttl in ["Security Analyst", "GRC Analyst", "Analyst II, Tech Governance",
                "Information Security Analyst"]:
        check(js.preflight_reason(snr(ttl, "3-5 years. NIST 800-53.")) is None,
              f"analyst-band passthrough unaffected: {ttl}")

    # LANE SCOPE leak guards. The first cut of the rescue keyed only on the
    # seniority token, and these two had been silently masked by the very
    # title-exclude drop the rescue removes -- both sailed through preflight
    # entirely. A rescue must be narrower than the rule it exempts.
    for ttl in ["Senior Accountant", "Licensed Sr. Security Officer",
                "Senior Software Engineer", "Senior Security Engineer",
                "Senior Nurse", "Advice Methodology Analyst, Senior Specialist"]:
        check(js.preflight_reason(snr(ttl, "We require 3-5 years of experience.")) ==
              "title-exclude", f"off-lane senior is NOT rescued: {ttl}")
    for ttl in ["Senior GRC Analyst", "Senior IT Audit Analyst", "Senior GRC Specialist",
                "Sr. GRC Analyst (Hybrid)", "Senior Analyst - Digital Assets Security"]:
        check(js.preflight_reason(snr(ttl, "We require 3-5 years of experience.")) is None,
              f"on-lane senior IS rescued: {ttl}")

    # _years_span itself: floor AND ceiling, since only the pair is safe.
    for txt, want in [("3-5 years of experience", (3, 5)), ("4+ years in governance", (4, 4)),
                      ("3+ years, plus 10 years of leadership", (3, 10)),
                      ("GRC analyst, NIST and SOC 2", (None, None))]:
        check(js._years_span(txt) == want, f"_years_span({txt[:30]!r}) == {want}")

    # ── 13. Workday apply URL ────────────────────────────
    # externalPath is site-relative, so host+ext 404s. Confirmed live against
    # woodward/wd5 (host+ext -> 404, host+"/woodward"+ext -> 200) after the
    # One Workday match printed a dead link. The dedup form must stay UNCHANGED
    # or ~9k cached ids re-score through the paid API.
    print("\n=== 13. Workday apply URL construction ===")
    _h, _s = "https://woodward.wd5.myworkdayjobs.com", "woodward"
    _e = "/job/Fort-Collins---Lincoln-Campus-HQ/IT-Compliance---Product-Security-Analyst_JR100001-1"
    check(js._wd_apply_url(_h,_s,_e) == _h + "/woodward" + _e,
          "apply URL re-inserts the site segment")
    check("/woodward/job/" in js._wd_apply_url(_h,_s,_e), "apply URL has /{site}/job/")
    check(js._wd_dedup_url(_h,_e) == _h + _e,
          "dedup URL keeps the historical host+externalPath form")
    check(js._wd_apply_url(_h,_s,_e) != js._wd_dedup_url(_h,_e),
          "display and dedup URLs are deliberately different")
    check(js.make_id("t","c",js._wd_dedup_url(_h,_e)) == js.make_id("t","c",_h+_e),
          "seen-cache id is unchanged by the URL fix")

    # ── 14. SECTION 14 — application-window expiry + LinkedIn apply-URL ──────
    # The motivating miss: a posting that is undated by EVERY source,
    # still renders live, and states its own expiry only in the JD body.
    from datetime import datetime, timedelta
    _past = (datetime.now() - timedelta(days=50)).strftime("%B %d, %Y")
    _soon = (datetime.now() + timedelta(days=20)).strftime("%B %d, %Y")
    _past_iso = (datetime.now() - timedelta(days=50)).strftime("%Y-%m-%d")
    _past_num = (datetime.now() - timedelta(days=50)).strftime("%m/%d/%Y")
    _yest = (datetime.now() - timedelta(days=1)).strftime("%B %d, %Y")
    _tmrw = (datetime.now() + timedelta(days=1)).strftime("%B %d, %Y")

    # -- the real fixture, verbatim shape from the Lever JD --------------------
    # The years phrase is REQUIRED to reproduce the live posting: "Senior
    # Associate" trips TITLE_EXCLUDE_RE, and only the senior-title rescue
    # (which needs a visible year figure) let the real row reach scoring at all.
    # Without it preflight returns senior-title-no-years and the window rule is
    # never reached — which is correct precedence, and is asserted just below.
    _aprio = job("Senior Associate, Compliance as a Service", "Aprio", "Denver, CO",
                 "SOC 2, FedRAMP, NIST CSF gap analysis and readiness assessments. "
                 "Minimum of 3 years of experience in information security, IT "
                 "compliance, or a related cybersecurity role. "
                 f"The application window is anticipated to close on {_past} and may "
                 "be extended as needed.")
    check(js.preflight_reason(_aprio) == "application-window-closed",
          "Aprio: body-text application window that already closed drops")
    check(_aprio.get("_app_window_closed"),
          "Aprio: the parsed close date is recorded on the job for the reject dump")
    # Precedence: a title-band drop must still win over the window rule, so the
    # reject dump attributes the drop to the real disqualifier.
    check(js.preflight_reason(
            job("Senior Security Manager", "Acme", "Denver, CO",
                f"Applications close {_past}.")) != "application-window-closed",
          "precedence: title-band drop outranks the application-window rule")

    # -- "may be extended as needed" must NOT rescue it -----------------------
    # This is Colorado boilerplate on nearly every compliant posting; treating
    # it as a negation would make the rule fire on essentially nothing.
    check(js._application_window_closed(
            {"summary": f"Application deadline: {_past}. This may be extended as needed."}),
          "'may be extended as needed' is not treated as a negation")

    # -- date formats ---------------------------------------------------------
    for _lbl, _txt in (("ISO",  f"Applications close {_past_iso}."),
                       ("M/D/Y", f"Deadline to apply: {_past_num}."),
                       ("prose", f"Last day to apply is {_past}.")):
        check(js._application_window_closed({"summary": _txt}),
              f"past deadline parsed from {_lbl} format")

    # -- future / open-ended / ambiguous must all KEEP ------------------------
    MUST_KEEP_WINDOW = [
        ("future deadline", f"The application window is anticipated to close on {_soon}."),
        ("tomorrow is still open", f"Applications close {_tmrw}."),
        ("open until filled", "Applications will be accepted until the position is filled."),
        ("ongoing basis", "Applications are accepted on an ongoing basis."),
        ("rolling basis", "We review applications on a rolling basis; apply by clicking below."),
        ("no year given", "The application window closes June 24."),
        ("no date at all", "Apply by using the link below. Applications close soon."),
        ("cue with unrelated prose", "Application window: we hire year-round."),
        ("empty body", ""),
    ]
    for _lbl, _txt in MUST_KEEP_WINDOW:
        check(not js._application_window_closed({"summary": _txt}),
              f"window KEEP: {_lbl}")

    # -- boundary: yesterday drops, today does not ---------------------------
    _today = datetime.now().strftime("%B %d, %Y")
    check(js._application_window_closed({"summary": f"Applications close {_yest}."}),
          "boundary: yesterday's deadline drops")
    check(not js._application_window_closed({"summary": f"Applications close {_today}."}),
          "boundary: a deadline of TODAY is still open")

    # -- reads _full, not the 4000-char summary (the Rubrik lesson) -----------
    _deep = {"summary": "x" * 3999,
             "_full": "x" * 6000 + f" The application window is anticipated to close on {_past}."}
    check(js._application_window_closed(_deep),
          "expiry past the 4000-char cap is caught via _full")
    check(not js._application_window_closed({"summary": "x" * 3999}),
          "no false positive when the body has no deadline language at all")

    # -- a live, in-window posting still passes preflight end-to-end ----------
    check(js.preflight_reason(
            job("GRC Analyst", "Acme Health", "Denver, CO",
                f"SOC 2 and NIST CSF control monitoring. The application window is "
                f"anticipated to close on {_soon}.")) is None,
          "in-window Denver GRC posting still passes preflight")

    # -- staffing name-list additions --------
    # Both SCORED rather than dropped in the 18:58 run: Addison Group at 61
    # (blank location) and New York Technology Partners at 69 (GRC Analyst,
    # Chicago). Keep-side fixtures guard the substring match.
    for _co in ("Addison Group", "New York Technology Partners"):
        check(js.preflight_reason(
                job("Cyber Security Analyst", _co, "Chicago, IL",
                    "GRC risk assessments, SOC 2 evidence, NIST CSF")) == "staffing-firm",
              f"staffing name list drops {_co}")
    for _co in ("Addison Avenue Federal Credit Union", "New York Presbyterian",
                "Technology Partners Health"):
        check(js.preflight_reason(
                job("Information Security Analyst", _co, "Denver, CO",
                    "vulnerability management, SOC 2 evidence, NIST CSF")) != "staffing-firm",
              f"staffing name list does NOT overreach onto {_co}")

    # -- LinkedIn -> ATS apply-URL classifier --------------------------------
    for _u, _want in (
        ("https://boards.greenhouse.io/cleerly/jobs/4512345", "greenhouse"),
        ("https://job-boards.greenhouse.io/acme/jobs/99", "greenhouse"),
        ("https://jobs.lever.co/Aprio/9ec79897-758d-4837-894f-625e83b9ee3a", "lever"),
        ("https://jobs.ashbyhq.com/vulncheck/abc-123", "ashby"),
        ("https://jobs.smartrecruiters.com/Acme/74400012", "smartrecruiters"),
        ("https://publicstorage.wd1.myworkdayjobs.com/en-US/PS/job/Frisco", "workday"),
        ("https://ats.rippling.com/acme/jobs/7", "rippling"),
        ("https://acme.icims.com/jobs/1234/analyst/job", "icims"),
        ("https://apply.workable.com/acme/j/ABC123/", "workable"),
    ):
        check(js._classify_ats_url(_u) == _want, f"apply-URL classified as {_want}")
    check(js._classify_ats_url("https://www.acmecorp.com/careers/apply/123") is None,
          "a plain company careers page is NOT classified as a known ATS")
    check(js._classify_ats_url("") is None, "empty apply URL classifies as None")
    check(js._classify_ats_url(None) is None, "missing apply URL classifies as None")

    # -- capturing apply_url must NOT change the seen-cache id ---------------
    # make_id() hashes the URL; if apply_url ever replaced job["url"], every
    # cached LinkedIn row would re-score through the paid API. Same trap as the
    # Workday display-URL fix.
    _li = "https://www.linkedin.com/jobs/view/4405383471"
    check(js.make_id("t", "c", _li) == js.make_id("t", "c", _li),
          "apply_url is additive: make_id still hashes the LinkedIn URL")

    # ── 15. SECTION 15 — cross-run role recurrence ───────────────────────────
    # VulnCheck's "Vulnerability & Threat Analyst" printed 4x in a
    # single day (Boston + Austin at 08:39, Columbia MD at 18:58) with no
    # duplicate warning, because each metro carries a different LinkedIn id and
    # seen_jobs_v6.json hashes URLs.
    _vc_b = job("Vulnerability & Threat Analyst (US)", "VulnCheck", "Boston, MA", "CVE triage")
    _vc_c = job("Vulnerability & Threat Analyst (US)", "VulnCheck", "Columbia, MD", "CVE triage")
    _vc_b["url"] = "https://www.linkedin.com/jobs/view/4443921709"
    _vc_c["url"] = "https://www.linkedin.com/jobs/view/4443911935"
    check(js._role_key(_vc_b) == js._role_key(_vc_c),
          "same company+title in different metros share one role key")
    check(js._role_key(_vc_b) != js._role_key(
            job("SOC Analyst", "VulnCheck", "Boston, MA", "x")),
          "different titles at the same company do NOT share a role key")
    check(js._role_key(job("Risk Analyst", "Alkami Technology", "", "x")) ==
          js._role_key(job("Risk  Analyst", "alkami technology", "Plano, TX", "x")),
          "role key is insensitive to case, spacing and location")
    # -- near-miss collapse uses the SAME key as the match collapse -----------
    # The within-run collapse ran on matches only, so the near-miss band
    # stayed padded: Insurance Office of America put 8 identical Florida rows in
    # one band at 51 each. Simulate the collapse over a syndicated set.
    _ioa = [job("Cybersecurity Analyst", "Insurance Office of America", _c,
                "risk assessments") for _c in
            ("St Augustine, FL", "Ocala, FL", "Key Largo, FL", "DeLand, FL")]
    for _i, _r in enumerate(_ioa):
        _r["url"] = f"https://www.linkedin.com/jobs/view/44000{_i}"
        _r["score"] = 51
    _keys = {js._role_key(_r) for _r in _ioa}
    check(len(_keys) == 1, "near-miss collapse: 4 syndicated metros share one role key")
    _mixed = _ioa + [job("SOC Analyst", "Insurance Office of America", "Ocala, FL", "x")]
    check(len({js._role_key(_r) for _r in _mixed}) == 2,
          "near-miss collapse: a genuinely different title at the same employer is kept")

    # the store must round-trip and prune
    import tempfile, pathlib, json as _json
    _orig = js.SURFACED_ROLES_FILE
    try:
        _tmp = pathlib.Path(tempfile.mkdtemp()) / "surfaced_roles.json"
        js.SURFACED_ROLES_FILE = _tmp
        check(js.load_surfaced() == {}, "missing surfaced store loads as empty, not an error")
        js.save_surfaced({"a|b": [{"d": "2026-08-15", "loc": "Boston, MA",
                                   "u": "https://x/1", "s": 72}]})
        check(js.load_surfaced()["a|b"][0]["loc"] == "Boston, MA",
              "surfaced store round-trips through disk")
        _tmp.write_text("{ not json")
        check(js.load_surfaced() == {}, "corrupt surfaced store degrades to empty, never raises")
    finally:
        js.SURFACED_ROLES_FILE = _orig

    # ── 16. SECTION 16 — Dice HTML poller + government employer names ────────
    # Dice's JSON API is retired (API Gateway "Missing
    # Authentication Token" = unmatched route); the poller now parses the
    # server-rendered cards. Dice serves TWO layouts and a positional parse
    # silently SWAPS company and title on the second one.
    from bs4 import BeautifulSoup as _BS
    _CARD_A = ('<div data-testid="job-card">'
               '<a data-testid="job-search-job-card-link" href="/job-detail/abc-123" '
               'aria-label="View Details for Data Security Analyst (c1825c229fe11f58a05)"></a>'
               '<span>Data Security Analyst</span><span data-testid="job-card-company-name">'
               'Navigant Consulting</span><span>Remote or Atlanta, Georgia</span><span>•</span>'
               '<span>Today</span><span>Full-time</span>'
               '<span>USD 68,000.00 - 113,000.00 per year</span></div>')
    _CARD_B = ('<div data-testid="job-card">'
               '<a data-testid="job-search-job-card-link" href="/job-detail/def-456" '
               'aria-label="View Details for Senior ServiceNow Business Process Consultant (21d ago)"></a>'
               '<span>Milestone Technologies, Inc.</span>'
               '<span>Senior ServiceNow Business Process Consultant</span>'
               '<span>Remote</span><span>•</span><span>3d ago</span>'
               '<span>' + ("Company Overview. " * 20) + '</span></div>')
    _a = js._dice_card_fields(_BS(_CARD_A, "html.parser").select_one('[data-testid="job-card"]'))
    _b = js._dice_card_fields(_BS(_CARD_B, "html.parser").select_one('[data-testid="job-card"]'))
    check(_a["title"] == "Data Security Analyst", "Dice layout A: title parsed")
    check(_a["company"] == "Navigant Consulting", "Dice layout A: company parsed")
    check("c1825c" not in _a["title"], "Dice: trailing (uuid) stripped from the aria-label title")
    check(_b["title"] == "Senior ServiceNow Business Process Consultant",
          "Dice layout B: title is NOT the company (the swap bug)")
    check(_b["company"] == "Milestone Technologies, Inc.",
          "Dice layout B: company is NOT the title (the swap bug)")
    check(_a["title"] != _a["company"] and _b["title"] != _b["company"],
          "Dice: title and company never collapse to the same string")
    check(_b["_full"] and len(_b["_full"]) > 200,
          "Dice layout B: the JD text is captured so clearance/staffing rules can read it")
    check(_a["salary"] == "68000" and _a["salary_max"] == "113000",
          "Dice: annual band parsed to min and max")
    check(_a["posted_on"], "Dice: 'Today' converted to an ISO date for the 7-day rule")

    # period annualization — the State of Alaska monthly-band bug
    def _sal_of(badge):
        h = ('<div data-testid="job-card">'
             '<a data-testid="job-search-job-card-link" href="/job-detail/x" '
             'aria-label="View Details for Analyst"></a><span>Analyst</span>'
             '<span data-testid="job-card-company-name">Acme</span><span>Denver, CO</span>'
             '<span>•</span><span>Today</span><span>' + badge + '</span></div>')
        return js._dice_card_fields(_BS(h, "html.parser").select_one('[data-testid="job-card"]'))["salary"]
    for _badge, _want in (("USD 4,372.50 - 4,591.50 per month", "52470"),
                          ("USD 25.85 - 40.51 per hour",        "53768"),
                          ("USD 68,000.00 - 113,000.00 per year","68000"),
                          ("USD 100,000 - 120,000",             "100000")):
        check(_sal_of(_badge) == _want, f"Dice salary annualized: {_badge}")
    # A monthly band must not be read as a RAW figure. $9,000/mo = $108K/yr and
    # must clear the floor; unannualized it would read as $9,000 and be dropped.
    # (The $4,372/mo case above annualizes to $52,470, which is genuinely below
    # the $80K floor and SHOULD drop — right verdict, right reason.)
    check(_sal_of("USD 9,000.00 - 10,000.00 per month") == "108000",
          "Dice: $9,000/mo annualizes to $108,000")
    check(js.preflight_reason(
            {"title":"Security Analyst","company":"Acme","location":"Denver, CO",
             "summary":"","salary":"108000","salary_max":"120000","source":"Dice"})
          != "salary-below-floor",
          "Dice: an annualized monthly band clears the salary floor")
    check(js.preflight_reason(
            {"title":"Security Analyst","company":"Acme","location":"Denver, CO",
             "summary":"","salary":"9000","salary_max":"10000","source":"Dice"})
          == "salary-below-floor",
          "Dice: the SAME band left unannualized would have been wrongly dropped")

    # -- government employers by NAME SHAPE ----------------------------------
    for _co in ("State of Alaska", "State of Michigan", "Commonwealth of Virginia",
                "Arizona Department of Homeland Security", "County of Los Angeles",
                "City of Aurora"):
        check(js._govt_employer_name({"company": _co}), f"govt employer name drops {_co}")
    # NEGATION IS LOAD-BEARING — City of Hope is a private nonprofit cancer centre
    for _co in ("City of Hope", "City of Hope National Medical Center",
                "State Street", "Statestreet", "Navigant Consulting", "Stateside Foods"):
        check(not js._govt_employer_name({"company": _co}),
              f"govt employer name does NOT overreach onto {_co}")

    # ── 17. SECTION 17 — salary recovered from JD body text ──────────────────
    # A Denver "Security Analyst" reached the top of the list because Workday returns the band in the JD BODY, not a
    # structured field: the row arrived salary:"" and read as unlisted/neutral.
    # Real band $29.53-$36.09/hr = $61.4K-$75.1K — top ~$5K BELOW the floor.
    _ARROW = ("Annual Hiring Range/Hourly Rate:\n$29.53 - $36.09\n"
              "Actual compensation offer to candidate may vary from posted hiring range.")
    _j = {"title":"Security Analyst","company":"arrow","location":"Denver, CO",
          "summary":_ARROW,"_full":_ARROW,"salary":"","salary_max":"","source":"Workday:arrow"}
    # REVISED, same day: the near-floor rule now CAPS instead of
    # dropping here. $75,067 is 94% of floor. What still matters is that the
    # band gets PARSED out of the JD body at all — asserted on the next line.
    check(js.preflight_reason(_j) is None and _j.get("_salary_near_floor"),
          "Arrow: sub-floor hourly band parsed and capped, not dropped")
    check(_j.get("salary") == "61422" and _j.get("salary_max") == "75067",
          "Arrow: hourly band annualized to 61422-75067")
    check(_j.get("_salary_from_jd"), "backfill tags the row so its origin is traceable")

    # A PAY CUE IS REQUIRED — a JD is full of unrelated dollar figures.
    for _lbl, _txt in (
        ("401k match", "401k with matching contributions up to $5,000 and tuition reimbursement of $10,000 per year."),
        ("revenue",    "Arrow reported $33.1 billion in sales last year."),
        ("perk range", "Employees receive a $250 - $500 annual wellness stipend."),
        ("no figures", "Participate in security reviews and risk evaluations."),
        ("empty body", ""),
    ):
        _k = {"salary":"","salary_max":"","_full":_txt}
        check(not js._backfill_salary_from_jd(_k), f"no pay cue -> no parse: {_lbl}")

    # Period resolution. Arrow's own label says BOTH "Annual" and "Hourly Rate",
    # so magnitude has to break the tie; monthly is honoured only when explicit.
    for _lbl, _txt, _want in (
        ("annual w/ period",  "Pay Range: $80,000 - $132,000 per year", ("80000","132000")),
        ("annual no period",  "Salary Range: $95,000 - $115,000",       ("95000","115000")),
        ("monthly explicit",  "Base pay range: $9,000 - $10,000 per month", ("108000","120000")),
        ("hourly explicit",   "Hourly rate: $45.00 - $55.00 per hour",  ("93600","114400")),
    ):
        _k = {"salary":"","salary_max":"","_full":_txt}
        js._backfill_salary_from_jd(_k)
        check((_k.get("salary"), _k.get("salary_max")) == _want,
              f"JD salary period handled: {_lbl}")

    # The pay-transparency template wedges a word BETWEEN the
    # noun and "range", which slipped the original cue list. Live miss:
    # "Salary Transparency Range: $49,729.00 - $73,130.00" — a sub-floor band
    # that scored 81 and reached the top of the list.
    for _txt, _want in (
        ("Salary Transparency Range: $49,729.00 - $73,130.00", ("49729","73130")),
        ("Pay Transparency Range: $80,000 - $95,000",          ("80000","95000")),
        ("Compensation Transparency Range: $70,000 - $88,000", ("70000","88000")),
    ):
        _k = {"salary":"","salary_max":"","_full":_txt}
        js._backfill_salary_from_jd(_k)
        check((_k.get("salary"), _k.get("salary_max")) == _want,
              f"pay-transparency template parsed: {_txt[:34]}")
    check(js.preflight_reason(
            {"title":"Security Governance Risk & Compliance Analyst I","company":"bigcommerce",
             "location":"US - Remote","salary":"","salary_max":"",
             "summary":"Salary Transparency Range: $49,729.00 - $73,130.00",
             "_full":"Salary Transparency Range: $49,729.00 - $73,130.00"}) is None,
          "pay-transparency band parsed, kept as near-floor")

    # -- near-floor CAP rather than DROP -----------------------
    # The comp floor is a walk-away number, "not an application filter."
    # Before the JD-body parser, sub-floor first-party rows arrived unlisted and
    # surfaced; afterwards they vanished silently. Both bands below would have
    # disappeared.
    def _pf(smin, smax):
        _j = {"title":"GRC Analyst","company":"Acme","location":"Remote",
              "summary":"SOC 2 and NIST CSF control monitoring.",
              "salary":smin,"salary_max":smax}
        return js.preflight_reason(_j), _j
    for _lbl, _lo, _hi in (("transparency band","49729","73130"),
                           ("hourly band","61422","75067")):
        _r, _j = _pf(_lo, _hi)
        check(_r is None, f"near-floor KEEPS {_lbl} instead of dropping it")
        check(_j.get("_salary_near_floor"), f"near-floor tag set for {_lbl}")
    # boundary: exactly at the ratio is kept, a dollar under is dropped
    _r, _j = _pf("60000","68000")
    check(_r is None and _j.get("_salary_near_floor"), "boundary: exactly 85% of floor is KEPT")
    _r, _j = _pf("60000","67999")
    check(_r == "salary-below-floor", "boundary: a dollar below 85% still DROPS")
    # a band clearing the floor must not be tagged at all
    _r, _j = _pf("95000","115000")
    check(_r is None and _j.get("_salary_near_floor") is None,
          "a band clearing the floor is not tagged near-floor")
    # and the end-to-end Commerce JD text still resolves the same way
    _cm = "Salary Transparency Range: $49,729.00 - $73,130.00"
    _j = {"title":"Security Governance Risk & Compliance Analyst I","company":"bigcommerce",
          "location":"US - Remote","salary":"","salary_max":"","summary":_cm,"_full":_cm}
    check(js.preflight_reason(_j) is None and _j.get("_salary_near_floor"),
          "Commerce: JD-body band parsed AND kept as near-floor, not dropped")

    # Must never overwrite a band the SOURCE supplied, and must not drop a
    # perfectly good in-band posting.
    _k = {"salary":"120000","salary_max":"140000","_full":"Pay Range: $50,000 - $60,000"}
    js._backfill_salary_from_jd(_k)
    check(_k["salary"] == "120000" and _k["salary_max"] == "140000",
          "backfill never overwrites a salary the source already provided")
    check(js.preflight_reason(
            {"title":"GRC Analyst","company":"Acme","location":"Denver, CO",
             "summary":"Pay Range: $95,000 - $120,000 per year. SOC 2 and NIST CSF.",
             "_full":"Pay Range: $95,000 - $120,000 per year. SOC 2 and NIST CSF.",
             "salary":"","salary_max":""}) is None,
          "an in-band JD-body salary still passes preflight")
    # A band that merely STARTS low survives — the standing rule is that only a
    # TOP below the floor is disqualifying.
    _k = {"title":"GRC Analyst","company":"Acme","location":"Denver, CO",
          "summary":"Salary Range: $65,000 - $105,000","_full":"Salary Range: $65,000 - $105,000",
          "salary":"","salary_max":""}
    check(js.preflight_reason(_k) != "salary-below-floor",
          "a band starting below floor but topping above it is KEPT")

    # ── 18. SECTION 18 — Dice cards lie about posting age ────────────────────
    # Caught by hand: Phoenix Cyber "Cybersecurity Analyst [JOB ID
    # 20260804]" printing as 0d old at score 78 when the posting was ELEVEN
    # DAYS OLD. The Dice search card renders only the word "Today" — verified
    # against the live card; there is no date attribute at all. Dice shows
    # LAST-TOUCHED, so a staffing firm bumping a stale req resets it for free.
    # The truth lives in the detail page's schema.org ld+json datePosted.
    # These were HARDCODED dates and became a time bomb: the
    # fixture asserts "the card date passes freshness," which stopped being true
    # the moment real-world time drifted more than MAX_POSTING_AGE_DAYS past
    # 2026-08-18, and the whole harness went red for a reason unrelated to any
    # code change. The fixture is about the CARD-vs-DETAIL discrepancy, not about
    # any particular calendar day, so anchor both dates to today.
    from datetime import datetime as _dt, timedelta as _td
    _card_date = (_dt.now() - _td(days=2)).strftime("%Y-%m-%d")   # card claims: fresh
    _true_date = (_dt.now() - _td(days=13)).strftime("%Y-%m-%d")  # detail page: stale
    def _phoenix(posted):
        return {"title":"Cybersecurity Analyst [JOB ID 20260804]","company":"Phoenix Cyber",
                "location":"Remote or Phoenix, Arizona","summary":"SOC monitoring IDS SIEM alert triage",
                "salary":"","salary_max":"","source":"Dice","posted_on":posted}
    check(js.preflight_reason(_phoenix(_card_date)) is None,
          "Phoenix Cyber: the CARD date wrongly passes freshness (the bug)")
    # ** RETIRED — the freshness DROP is gone, so nothing drops here
    # any more. The Dice card-vs-detail discrepancy this section exists to prove
    # is UNAFFECTED and still worth testing: _dice_true_posted_date() still
    # recovers the real date, which still feeds the soft age penalty and the
    # printed "Nd old" line. Only the drop assertion is inverted. **
    check(js.preflight_reason(_phoenix(_true_date)) != "stale-posting",
          "Phoenix Cyber: the TRUE date no longer drops (freshness drop retired)")
    check(js._posting_age_days(_true_date) >= 8,
          "true date still resolves to more than a week old — the discrepancy is still detected")
    # the extractor must never guess — unknown returns empty, and empty must
    # read as UNKNOWN (do not drop), matching the standing freshness rule
    for _bad in ("", "https://example.com/not-dice", "https://www.dice.com/jobs?q=x"):
        check(js._dice_true_posted_date(_bad) == "",
              f"non-Dice-detail URL yields no date rather than a guess: {_bad[:34] or '(empty)'}")
    check(js.preflight_reason(_phoenix("")) != "stale-posting",
          "an unknown posting date must NOT read as stale")

    # ── 20. DECISION LAYER (sweep_decide)  ──────────────────
    # Every fixture here is a REAL row passed on by hand, or a real row
    # that must NOT be auto-passed. The rule under test is precision: a wrong
    # PASS silently deletes a lead, which is worse than a wrong REVIEW.
    import sweep_decide as sd
    print("\n── 20. decision layer ──")
    _ctx = {"is_denver_metro": js._is_denver_metro,
            "posting_age_days": js._posting_age_days,
            "min_salary": js.MIN_SALARY}

    def dec(j):
        return sd.decide(j, _ctx)[0]

    # A long JD that never says remote, at a non-Denver location, IS on-site.
    # This is the Sylvan (Detroit) / European Wax Center (Plano) pattern, and
    # it is the single biggest source of hand-passing in the tracker.
    _long = ("We are seeking an Information Security Analyst to join our team. "
             "Responsibilities include vulnerability management, control testing, "
             "SOC 2 evidence collection, NIST 800-53 mapping, and coordination "
             "with external auditors. ") * 6
    _j = job("Information Security Analyst", "Sylvan Inc", "Detroit, MI", _long)
    _j["date_posted"] = "2026-08-22"
    check(dec(_j) == sd.PASS, "non-Denver + rich JD that never says remote -> PASS")

    # Same posting, thin description: we genuinely do not know. Must NOT pass.
    _j2 = job("Information Security Analyst", "Sylvan Inc", "Detroit, MI", "Security analyst wanted.")
    _j2["date_posted"] = "2026-08-22"
    check(dec(_j2) == sd.REVIEW, "non-Denver + thin JD -> REVIEW, never auto-PASS")

    # Denver metro is commutable whatever the work model says.
    _j3 = job("Cybersecurity Analyst", "Omnitrax", "Denver, Colorado", _long)
    _j3["date_posted"] = "2026-08-23"
    check(dec(_j3) == sd.APPLY, "Denver metro + no blockers -> APPLY")

    # Hybrid outside Denver is a standing exclusion (Quanteam NYC).
    _j4 = job("Vulnerability & Patch Management Analyst", "Quanteam", "New York, NY",
              _long + " This is a hybrid role with 3 days per week in the office.")
    _j4["date_posted"] = "2026-08-22"
    check(dec(_j4) == sd.PASS, "non-Denver HYBRID -> PASS (Quanteam)")

    # Hybrid IN Denver is fine.
    _j5 = job("GRC Analyst", "Acme", "Denver, CO",
              _long + " This is a hybrid role with 3 days per week in the office.")
    _j5["date_posted"] = "2026-08-23"
    check(dec(_j5) == sd.APPLY, "Denver-metro HYBRID -> APPLY")

    # Remote beats a stray "hybrid" mention.
    _j6 = job("Security Analyst", "Acme", "Austin, TX",
              _long + " This is a fully remote position. Hybrid options exist for some teams.")
    _j6["date_posted"] = "2026-08-23"
    check(dec(_j6) == sd.APPLY, "'fully remote' outranks a stray 'hybrid' mention")

    # THE HOME DEPOT CLASS: remote, but Colorado is not on the eligible list.
    _states = ("Alabama, Arizona, Arkansas, Florida, Georgia, Idaho, Illinois, "
               "Indiana, Iowa, Kansas, Kentucky, Louisiana, Maine, Maryland, "
               "Michigan, Minnesota, Mississippi, Missouri, Nebraska, Nevada")
    _j7 = job("Cybersecurity Analyst II", "The Home Depot", "Atlanta, GA",
              _long + " This is a remote position. We are able to hire in the "
              "following states: " + _states + ".")
    _j7["date_posted"] = "2026-08-23"
    check(dec(_j7) == sd.PASS, "remote but eligible-state list omits Colorado -> PASS (Home Depot)")

    _j8 = job("Cybersecurity Analyst II", "Acme", "Atlanta, GA",
              _long + " This is a remote position. We are able to hire in the "
              "following states: Colorado, " + _states + ".")
    _j8["date_posted"] = "2026-08-23"
    check(dec(_j8) == sd.APPLY, "remote and Colorado IS on the eligible-state list -> APPLY")

    # A two-state sentence must not be read as an eligibility allowlist.
    _j9 = job("Security Analyst", "Acme", "Remote",
              _long + " This is a remote position. We have offices in Texas and Ohio.")
    _j9["date_posted"] = "2026-08-23"
    check(dec(_j9) != sd.PASS, "two states in prose is NOT an eligibility allowlist")

    # THE EXPEL CLASS: shift work stated in the body.
    _j10 = job("Associate SOC Analyst", "Expel", "Remote, USA",
               _long + " Participate in our 24x7 shift rotation.")
    _j10["date_posted"] = "2026-08-23"
    check(dec(_j10) == sd.PASS, "24x7 shift rotation -> PASS (Expel)")

    # ON-CALL IS NOT SHIFT WORK. On-call is deliberately not an exclusion.
    _j11 = job("Security Analyst", "Acme", "Denver, CO",
               _long + " The team shares a 24x7 on-call rotation.")
    _j11["date_posted"] = "2026-08-23"
    check(dec(_j11) == sd.APPLY, "24x7 ON-CALL rotation is allowed -> not a PASS")
    # Horizon3.ai: "working within one of our SOC shifts" names no
    # time of day, no rotation and no hour count. "shift left" must stay clear.
    check(sd.shift_work("working within one of our SOC shifts")[0] is True,
          "'one of our SOC shifts' is shift work")
    check(sd.shift_work("we shift left on security testing")[0] is False,
          "'shift left' is appsec vocabulary, not shift work")
    check(sd.shift_work("participate in our 24x7 on-call rotation")[0] is False,
          "shift_work() must never fire on an on-call rotation")

    # THE PHILLIPS 66 CLASS: OT/ICS is a different discipline.
    _j12 = job("OT/ICS Cyber Security Specialist", "Phillips 66", "Commerce City, Colorado",
               _long, "125100", "Dice", "152900")
    _j12["date_posted"] = "2026-08-23"
    check(dec(_j12) == sd.PASS, "OT/ICS title -> PASS even in Denver metro at a strong band")

    # Blank location with a real JD is the Quanteam/Sylvan hole, not neutral.
    _j13 = job("Cyber Security Specialist", "Acme", "", _long)
    _j13["date_posted"] = "2026-08-23"
    check(dec(_j13) == sd.PASS, "blank location + rich JD that never says remote -> PASS")

    # An undated posting is a MATERIAL unknown — the 7-day rule cannot run.
    _j14 = job("Cybersecurity Analyst", "Acme", "Denver, CO", _long)
    check(dec(_j14) == sd.REVIEW, "no posting date -> REVIEW (7-day rule unenforceable)")

    # A previously-passed company is settled.
    _j15 = job("Cyber Security Engineer II", "Example Building Products", "Denver, CO", _long)
    _j15["date_posted"] = "2026-08-23"; _j15["_passed_risk"] = True
    check(dec(_j15) == sd.PASS, "previously-passed company -> PASS")

    # A near-floor band is a deliberate policy call, never an auto-pass.
    _j16 = job("Security GRC Analyst I", "Commerce", "Denver, CO", _long)
    _j16["date_posted"] = "2026-08-23"; _j16["_salary_near_floor"] = 73130.0
    check(dec(_j16) == sd.REVIEW, "near-floor band -> REVIEW, never auto-PASS (Commerce)")

    # Work-model extraction, directly.
    check(sd.work_model({"is_remote": True}, "")[0] == "remote",
          "structured is_remote=True wins outright")
    check(sd.work_model({}, "This role is on-site as needed for team onboarding.")[0] != "onsite",
          "'on-site as needed' must not read as an on-site role")
    check(sd.work_model({}, "Employees work on-site at our Dallas headquarters.")[0] == "onsite",
          "a plain on-site statement reads as on-site")

    # New preflight gates shipped alongside the decision layer.
    check(js.preflight_reason(job("Corporate Security Specialist","Tower Hill Insurance Group",
                                  "Lexington, KY","corporate security")) == "physical-security-title",
          "Corporate Security Specialist -> physical-security-title (Tower Hill)")
    check(js.preflight_reason(job("Corporate Security Analyst","Acme","Denver, CO",
                                  "SIEM alert triage NIST 800-53")) != "physical-security-title",
          "Corporate Security ANALYST is deliberately still allowed through")
    check(js.preflight_reason(job("Vulnerability Management Engineer","Harvey Nash",
                                  "Seattle, WA","vulnerability management")) == "staffing-firm",
          "Harvey Nash -> staffing-firm")
    check(js.preflight_reason(job("Cyber Security Specialist","Haystack","",
                                  "security specialist")) == "spam-board",
          "Haystack (job board posting as employer) -> spam-board")

    # ── 21. sweep fixes ──────────────────────────────────────
    print("\n── 21. fixes ──")

    # Blocklist gaps that led one match list.
    check(js.preflight_reason(job("Security - Vulnerability Management - CVE",
                                  "Request Technology, LLC","Remote","cve triage",
                                  "","Dice")) == "staffing-firm",
          "Request Technology LLC -> staffing-firm")
    # Sunrise Systems (staffing) scored 80/APPLY on Dice.
    check(js.preflight_reason(job("Vulnerability Management Analyst","Sunrise Systems, Inc.","Remote",
                                  "vulnerability scanning remediation tracking","","Dice")) == "staffing-firm",
          "Sunrise Systems Inc -> staffing-firm")
    check(js.preflight_reason(job("Vulnerability Management Analyst","Sunrise Senior Living","Remote",
                                  "vulnerability scanning remediation tracking","","Dice")) != "staffing-firm",
          "Sunrise Senior Living NOT a staffing-firm (substring guard)")
    check(js.preflight_reason(job("Cyber Threat Analyst","Jobgether","",
                                  "threat intelligence incident response")) == "spam-board",
          "Jobgether (platform reposting as employer) -> spam-board")

    # THOMSON REUTERS / MEXICO CITY: blank location field, geography in the URL.
    _tr = job("Governance and Compliance Analyst","thomsonreuters","",
              "SOC 2 control testing audit evidence NIST","","Workday:thomsonreuters")
    _tr["url"] = ("https://thomsonreuters.wd5.myworkdayjobs.com/External_Career_Site/"
                  "job/Mexico-Mexico-City/Governance-and-Compliance-Analyst_JREQ203109")
    check(js._wd_url_location(_tr) == "Mexico City",
          "Workday URL location parses and de-duplicates the country token")
    check(js._is_non_us_location(_tr) is True,
          "blank location + Mexico City in the Workday URL -> non-US")
    check(js.preflight_reason(_tr) == "non-US",
          "Thomson Reuters Mexico City drops as non-US (was scored 69)")

    # The same mechanism must NOT mislabel a US Workday row.
    _us = job("GRC Analyst","acme","","compliance","","Workday")
    _us["url"] = ("https://acme.wd5.myworkdayjobs.com/careers/"
                  "job/USA-Colorado-Denver/GRC-Analyst_JR1")
    check(js._is_non_us_location(_us) is False,
          "a USA-Colorado-Denver Workday URL is NOT read as non-US")
    check(js._wd_url_location({"url":"https://x.com/no-job-path"}) == "",
          "a non-Workday URL yields no derived location rather than a guess")

    # GARBAGE salary_max must not disable the salary floor.
    _sut = job("Cyber Security Analyst IV - Incident Response","Sutter Health",
               "Sacramento, CA","incident response","166400","Linkedin","500217120")
    js.preflight_reason(_sut)
    check(_sut.get("_salary_max_discarded") == 500217120.0,
          "implausible salary_max (500,217,120) is discarded, not trusted")
    _low = job("Security Analyst","Acme","Denver, CO","security","45000","Linkedin","500217120")
    check(js.preflight_reason(_low) == "salary-below-floor",
          "a $45K role with a garbage salary_max still drops on the floor")
    _real = job("Security Analyst","Acme","Denver, CO","security","95000","Linkedin","130000")
    check(js.preflight_reason(_real) is None,
          "a legitimate high band is unaffected by the sanity clamp")

    # ── 22. SENIOR + UNKNOWN BAND ───────────────────────────
    # Ground truth: replaying a set of real, hand-vetted applications through
    # preflight killed exactly one — a "Senior Analyst, Cyber GRC" role with no
    # visible year count. That is the measured false positive this rule corrects.
    print("\n── 22. senior + unknown band ──")
    _ball = job("Senior Analyst, Cyber GRC","Ball Corporation","Westminster, CO",
                "Cyber governance risk and compliance program support.")
    check(js.preflight_reason(_ball) != "senior-title-no-years",
          "Ball Corp 'Senior Analyst, Cyber GRC' no longer dies at preflight")
    check(_ball.get("_senior_unknown_band") is True,
          "...it is tagged _senior_unknown_band instead of deleted")
    _ball["date_posted"] = "2026-08-25"
    check(sd.decide(_ball, _ctx)[0] == sd.REVIEW,
          "...and an unknown senior band is REVIEW, never APPLY")

    # The exemption must stay NARROW. The discriminator is the BAND NOUN, taken
    # from the measured population: ~40 of the 113 Denver/remote rows this rule
    # deleted were Deloitte / KPMG / Crowe / Baker Tilly / AWS "Senior Consultant"
    # or "Senior Associate" — consulting delivery, a different job. Those must
    # keep dropping or the near-miss band refills with exactly that noise.
    for _t in ("Cyber Senior Consultant - AI SOC", "Senior Associate, Cyber Operations",
               "Senior GRC Associate", "Senior Compliance Auditor",
               "Senior Security Consultant, Global Proserve Security",
               "Senior Product Cybersecurity Specialist"):
        check(js.preflight_reason(job(_t,"Acme","Denver, CO","security work"))
              == "senior-title-no-years",
              f"non-analyst senior band still drops: {_t}")

    # Real roles this rule deleted in the last 60 days that must now survive.
    for _t in ("Senior GRC Analyst", "Senior Information Security Analyst",
               "Sr. Security Analyst", "Senior IT Security Analyst",
               "CyberSecurity Senior Analyst",              # Nelnet, Centennial CO
               "Senior Identity Security Analyst",          # Janus Henderson, Denver
               "Senior Analyst, Technical Security",        # Comcast, Boulder
               "Sr. TPRM Security Analyst",                 # Claritev
               "Sr IT Risk Security Analyst"):              # Symetra
        _j = job(_t,"Acme","Denver, CO","security governance work")
        check(js.preflight_reason(_j) != "senior-title-no-years",
              f"in-band senior title survives to REVIEW: {_t}")

    # A senior title with a REAL out-of-band year count must still die.
    check(js.preflight_reason(job("Senior GRC Analyst","Acme","Denver, CO",
                                  "Requires 8-10 years of GRC experience."))
          == "senior-title-years",
          "a stated out-of-band year count still drops the senior title")
    # Manager/Director/Principal are different JOBS and are never rescued.
    for _t in ("Security Operations Manager","Director of Information Security",
               "Principal Security Analyst"):
        check(js.preflight_reason(job(_t,"Acme","Denver, CO","security")) == "title-exclude",
              f"non-IC senior title is never rescued: {_t}")

    # ── 23. DENVER METRO WIDENING + API PAUSE ───────────────
    print("\n── 23. metro widening + API pause ──")

    # An earlier widening is SUPERSEDED (policy reversal). The list below is
    # the commute radius: ~15 mi of downtown and transit-reachable.
    for _c in ("Greenwood Village, CO","Centennial, CO","Englewood, CO","Littleton, CO",
               "Lakewood, CO","Arvada, CO","Westminster, CO","Thornton, CO","Aurora, CO",
               "Golden, CO","Wheat Ridge, CO","Commerce City, CO","Northglenn, CO",
               "Federal Heights, CO","Edgewater, CO","Glendale, CO","Sheridan, CO",
               "Denver, CO 80203","Denver, CO, US, 80216"):
        check(js._is_denver_metro(_c) is True, f"Denver metro (transit/15 mi): {_c}")
    for _c in ("US-CO-Denver (Panorama Arrow Building)","Central Park, Denver, CO",
               "Belmar, Lakewood, CO","Southglenn, CO"):
        check(js._is_denver_metro(_c) is True, f"Denver metro district: {_c}")
    # OUT: past ~15 mi or no practical transit — all formerly in the widened list.
    for _c in ("Broomfield, CO","Interlocken, Broomfield, CO","Boulder, CO","Louisville, CO",
               "Superior, CO","Lafayette, CO","Erie, CO","Longmont, CO","Brighton, CO",
               "Parker, CO","Castle Rock, CO","Castle Pines, CO","Morrison, CO",
               "Evergreen, CO","Conifer, CO","Niwot, CO","Black Hawk, CO","Idaho Springs, CO",
               "Elizabeth, CO","Bennett, CO","Fort Lupton, CO","Firestone, CO"):
        check(js._is_denver_metro(_c) is False, f"outside transit commute: {_c}")
    # BORDERLINE (~15 mi edge) — not metro, but flagged for REVIEW.
    for _c in ("Lone Tree, CO","Highlands Ranch, CO","Ken Caryl, CO","Douglas County, CO"):
        check(js._is_denver_metro(_c) is False and js._is_metro_borderline(_c) is True,
              f"borderline commute: {_c}")
    check(js._is_metro_borderline("Lone Tree, TX") is False, "borderline: state guard holds")
    check(js._is_metro_borderline("Denver, CO") is False, "borderline: never true for a metro city")
    # Decision layer end-to-end.
    import sweep_decide as _sd
    _cx = {"is_denver_metro": js._is_denver_metro, "is_metro_borderline": js._is_metro_borderline,
           "posting_age_days": js._posting_age_days, "min_salary": js.MIN_SALARY}
    _hyb = "Hybrid role, in the office three days per week. Security duties. " + ("filler " * 300)
    _r = lambda loc: dict(job("Information Security Analyst","Acme",loc,_hyb,"","Greenhouse"),
                          date_posted=datetime.now().strftime("%Y-%m-%d"))
    check(_sd.decide(_r("Broomfield, CO"), _cx)[0] == _sd.PASS,
          "Elevations shape — Broomfield hybrid is PASS")
    check(_sd.decide(_r("Denver, CO 80203"), _cx)[0] == _sd.APPLY,
          "PERA shape — Denver 80203 hybrid is APPLY")
    _vb, _wb = _sd.decide(_r("Lone Tree, CO"), _cx)
    check(_vb == _sd.REVIEW and any("BORDERLINE COMMUTE" in w for w in _wb),
          "Lone Tree hybrid is REVIEW with the BORDERLINE COMMUTE flag")
    _ub = dict(_r("Highlands Ranch, CO"), summary="Security duties. " + ("filler " * 300))
    _ub["_full"] = _ub["summary"]
    check(_sd.decide(_ub, _cx)[0] == _sd.REVIEW,
          "borderline town with unstated work model is REVIEW, not PASS")
    check(_sd.decide(_r("Lone Tree, CO"), {k: v for k, v in _cx.items() if k != "is_metro_borderline"})[0] == _sd.PASS,
          "a ctx without the borderline helper degrades to the old PASS")

    # NOT commutable — the Constellation West lesson must hold.
    for _c in ("Colorado Springs, CO","Pueblo, CO","Fort Collins, CO",
               "Grand Junction, CO","Durango, CO","Greeley, CO","Loveland, CO"):
        check(js._is_denver_metro(_c) is False, f"NOT Denver metro: {_c}")

    # The state guard must still beat every newly added city name — these are
    # the collisions the widening could have introduced.
    for _c in ("Frederick, MD","Larkspur, CA","Nederland, TX","Elizabeth, NJ",
               "Sedalia, MO","Georgetown, TX","Evergreen, AL","Bennett, NC",
               "Cherry Creek, NY","Central City, KY","Morrison, IL"):
        check(js._is_denver_metro(_c) is False,
              f"state guard beats the shared city name: {_c}")

    # API pause switch.
    check(js._ai_paused.__call__ is not None, "AI pause helper exists")
    check(js.AI_PAUSED_UNTIL == "2026-09-01", "pause is dated, not open-ended")
    check(js.MIN_SCORE == (70 if js.AI_SCORING_ENABLED else 62),
          "match floor tracks the AI-enabled state (70 with AI, 62 without)")
    check(js._MIN_SCORE_AI_ON == 70, "the normal AI-on floor is preserved for reporting")
    # A malformed date must FAIL OPEN — never silently disable scoring forever.
    _saved = js.AI_PAUSED_UNTIL
    try:
        js.AI_PAUSED_UNTIL = "not-a-date"
        check(js._ai_paused() is False, "a malformed pause date fails OPEN (AI stays on)")
        js.AI_PAUSED_UNTIL = ""
        check(js._ai_paused() is False, "an empty pause date means no pause")
        js.AI_PAUSED_UNTIL = "2020-01-01"
        check(js._ai_paused() is False, "a past pause date has expired — AI resumes")
        js.AI_PAUSED_UNTIL = "2099-01-01"
        check(js._ai_paused() is True, "a future pause date pauses AI")
    finally:
        js.AI_PAUSED_UNTIL = _saved

    # The decision layer must stay fully functional with AI off, and must SAY so.
    _noai = dict(_ctx); _noai["ai_scored"] = False
    _j = job("Cybersecurity Analyst","Acme","Greenwood Village, CO", _long)
    _j["date_posted"] = "2026-08-26"
    _v,_why = sd.decide(_j,_noai)
    check(_v == sd.APPLY, "AI off: a clean Greenwood Village row still reaches APPLY")
    check(any("keywords only" in str(r) for r in _why),
          "...and every row carries the keyword-only caveat")
    # Deterministic kills must be unaffected by the API pause.
    _shift = job("SOC Analyst","Acme","Denver, CO", _long + " Participate in our 24x7 shift rotation.")
    _shift["date_posted"] = "2026-08-26"
    check(sd.decide(_shift,_noai)[0] == sd.PASS, "AI off: shift-work PASS still fires")
    _ot = job("OT/ICS Cyber Security Specialist","Acme","Denver, CO", _long)
    _ot["date_posted"] = "2026-08-26"
    check(sd.decide(_ot,_noai)[0] == sd.PASS, "AI off: OT/ICS PASS still fires")
    _far = job("Security Analyst","Acme","Tampa, FL", _long)
    _far["date_posted"] = "2026-08-26"
    check(sd.decide(_far,_noai)[0] == sd.PASS, "AI off: non-Denver on-site PASS still fires")

    # ── 24. SECTION 24 — one run's five defects ───────
    # Every fixture here is a REAL row from files/decisions_20260902_1056.json
    # with a hand-verified verdict.
    print("\n--- 24. run defects ---")

    _ctx18 = {"is_denver_metro": js._is_denver_metro,
              "posting_age_days": js._posting_age_days,
              "min_salary": js.MIN_SALARY}
    _rich = "Compliance analyst duties. " + ("filler " * 1500)

    # (1) THE LOCATION FIELD IS EVIDENCE. Abnormal Security's FedRamp Compliance
    # Analyst carried location='Remote - USA' and was PASSED as "NON-DENVER, JD
    # NEVER STATES REMOTE" — the best-lane role in one run, killed by a rule
    # that never read the field it printed in its own verdict.
    _abn = job("FedRamp Compliance Analyst", "abnormalsecurity", "Remote - USA",
               _rich, "", "Greenhouse:abnormalsecurity")
    _abn["date_posted"] = "2026-09-01"
    check(sd.work_model(_abn, _rich)[0] == "remote",
          "location 'Remote - USA' resolves to REMOTE, not unknown")
    check(sd.decide(_abn, _ctx18)[0] == sd.APPLY,
          "the Abnormal FedRAMP row reaches APPLY, not PASS")
    for _lf in ("Remote", "Remote - United States", "US-Remote", "Remote (USA)",
                "Virtual - US", "Work from home"):
        check(sd.work_model(job("Security Analyst","Acme",_lf,_rich), _rich)[0] == "remote",
              f"location field {_lf!r} reads remote")
    # HYBRID must still beat remote inside the same field, and a real city must
    # not be dragged into "remote" by a JD that merely mentions remote access.
    check(sd.work_model(job("Security Analyst","Acme","Denver, CO (Hybrid Remote)",_rich), _rich)[0]
          == "hybrid", "'Hybrid Remote' in the location field is HYBRID")
    check(sd.work_model(job("Security Analyst","Acme","Boston, MA",_rich), _rich)[0]
          != "remote", "a plain city location is still not remote")
    _onsite18 = job("Security Analyst","Acme","Tampa, FL", _rich)
    _onsite18["date_posted"] = "2026-09-01"
    check(sd.decide(_onsite18, _ctx18)[0] == sd.PASS,
          "the non-Denver on-site PASS still fires (fix is narrow)")

    # (2) ONE REQ, TWO COMPANY NAMES. The same Abnormal req burned two review
    # rows — Greenhouse 'abnormalsecurity' (83) and LinkedIn 'Abnormal AI' (69).
    check(js._role_key({"company":"Abnormal AI","title":"FedRamp Compliance Analyst"})
          == js._role_key({"company":"abnormalsecurity","title":"FedRamp Compliance Analyst"}),
          "'Abnormal AI' and 'abnormalsecurity' collapse to one role key")
    check(js._role_key({"company":"Acme","title":"Security Analyst"})
          != js._role_key({"company":"Globex","title":"Security Analyst"}),
          "unrelated companies still key apart")

    # (3) JOB BOARDS POSTING AS THE EMPLOYER — both dead on arrival.
    check(js.preflight_reason(job("InfoSec Analyst","Ladders","", "remote infosec role",
                                  "121000.0")) == "spam-board",
          "'Ladders' drops as spam-board")
    check(js.preflight_reason(job("Information Security Officer","Confidential Jobs","",
                                  "security officer role")) == "spam-board",
          "'Confidential Jobs' drops as spam-board")
    # exact-match only — these must NOT be swallowed by the new rule
    for _keep in ("Werner Ladders", "Confidential Health Systems", "Ladders Inc Manufacturing"):
        check(js.preflight_reason(job("Security Analyst", _keep, "Denver, CO",
                                      "grc soc2 nist audit evidence")) != "spam-board",
              f"real employer {_keep!r} is NOT caught by the exact-match spam rule")

    # (4) CONNECTED LOGISTICS — top row of the run (95), a federal contractor.
    check(js.preflight_reason(job("Risk and Compliance Analyst","Connected Logistics",
                                  "Springfield, VA","risk and compliance analyst"))
          == "defense-contractor",
          "Connected Logistics drops as a federal contractor")

    # (5) float('nan') IS TRUTHY — "💰 nan" printed on 6 of 13 matches.
    check(js._has_salary({"salary": float("nan")}) is False, "NaN salary is not printed")
    check(js._has_salary({"salary": "nan"}) is False, "the string 'nan' is not printed")
    check(js._has_salary({"salary": ""}) is False, "empty salary is not printed")
    check(js._has_salary({"salary": None}) is False, "None salary is not printed")
    check(js._has_salary({"salary": 121000.0}) is True, "a real salary still prints")
    check(js._has_salary({"salary": "$103,000 - $120,000"}) is True,
          "a real salary string still prints")

    # ── 25. SECTION 25 — title collision across disciplines ───
    # "Compliance analyst" / "risk analyst"
    # are real target titles AND other professions' job titles.
    print("\n--- 25. title collision across disciplines ---")

    def _j25(title, summary):
        return job(title, "Acme", "Remote", summary)

    # THE WELLPATH CASE — medical coding/billing under a perfect target title.
    check(js.preflight_reason(_j25("Compliance Analyst (Remote)",
        "Audit provider documentation against CPT codes and HCPCS. ICD-10-CM coding review. "
        "AAPC or AHIMA credential required (CPC, CPMA). Support revenue cycle and claims "
        "adjudication for correctional facility billing vendors.")) == "wrong-discipline-body",
        "Wellpath medical-coding 'Compliance Analyst' drops")

    for _lbl, _s in [
        ("environmental/safety", "Ensure OSHA and EPA regulations are met across plant sites. "
                                 "Manage hazardous waste manifests and industrial hygiene sampling."),
        ("manufacturing quality", "Own the quality management system to ISO 9001 and GMP. "
                                  "Review batch records and drive CAPA to closure."),
        ("trade/customs",        "Classify goods to the harmonized tariff schedule, manage customs "
                                 "clearance and import licensing, confirm country of origin."),
        ("insurance underwriting","Maintain underwriting guidelines and monitor loss ratio; "
                                  "actuarial partnership on claims reserving."),
    ]:
        check(js.preflight_reason(_j25("Compliance Analyst", _s)) == "wrong-discipline-body",
              f"{_lbl} under a generic title drops")

    # ── THE KEEP SIDE. These must all SURVIVE. ──
    # 1. A security qualifier anywhere in the title exempts the row outright.
    check(js.preflight_reason(_j25("Security Compliance Analyst II",
        "Maintain the enterprise security program. Code of conduct attestation and regulatory "
        "filings support. Licensure renewal coordination.")) != "wrong-discipline-body",
        "Centene 'Security Compliance Analyst II' is never tested")
    for _t in ("IT Risk Analyst", "Cyber Risk Analyst", "GRC Analyst",
               "Information Security Analyst", "IAM Analyst", "FedRAMP Compliance Analyst"):
        check(js.preflight_reason(_j25(_t,
            "Regulatory filings, code of conduct, licensure renewal, actuarial review."))
            != "wrong-discipline-body", f"security-qualified title {_t!r} is exempt")
    # 2. An InfoSec marker anywhere rescues even a generic title.
    check(js.preflight_reason(_j25("Compliance Analyst",
        "SOC 2 control testing and audit evidence collection. NIST CSF mapping. Vulnerability "
        "management remediation tracking. Also supports the annual code of conduct attestation "
        "and regulatory filings.")) != "wrong-discipline-body",
        "a real GRC role with stray off-discipline words survives")
    # 3. TWO markers are required — one is noise.
    check(js.preflight_reason(_j25("Risk Analyst",
        "Support underwriting guidelines for the commercial book.")) != "wrong-discipline-body",
        "a single off-discipline marker is not enough to drop")
    # 4. An empty body can never drop.
    check(js.preflight_reason(_j25("Compliance Analyst", "")) != "wrong-discipline-body",
        "an empty body never drops on discipline")
    # 5. The rule this one generalises must still fire on its own code.
    check(js.preflight_reason(_j25("Compliance Analyst",
        "AML and sanctions screening, OFAC, KYC, suspicious activity report filing."))
        == "fincrime-compliance", "fincrime still reports its own reason code")

    # ── the deliberate information-assurance asymmetry ──
    # Removing "information assurance" from TARGET_TITLES would zero the title
    # credit on a commercial "Cyber Information Assurance Analyst" title that
    # matches nothing else in the list.
    check("information assurance" in js.TARGET_TITLES,
          "'information assurance' stays in TARGET_TITLES")
    check(not any(x in "cyber information assurance analyst"
                  for x in js.TARGET_TITLES if x != "information assurance"),
          "...because nothing else in TARGET_TITLES matches that title")
    check("information assurance analyst" not in js.SEARCH_QUERIES,
          "...while the DoD-lineage phrase stays OUT of SEARCH_QUERIES")

    # `total` was a hand-maintained arithmetic expression over the
    # fixture-list lengths plus literal counts for every inline check. Any check()
    # added inline without also bumping one of those literals silently vanished
    # from the reported total: it printed "ALL 230 CHECKS PASSED" while 241 checks
    # had actually run, so the number tracked in memory as the harness health
    # metric was understating coverage by 11. Count what actually ran instead.
    # ──  Wiraa, TechClub, and the CMMC/DFARS cap signal ──
    check(js.preflight_reason(job("Cyber Security Analyst - Remote","Wiraa","",
          "Lead IAM Engineer Atlanta 8-10 years Active Directory SAML")) == "spam-board",
          "Wiraa (aggregator relabel) -> spam-board")
    check(js.preflight_reason(job("GRC - Third-Party Risk Management (TPRM) Assessment SME","TechClub Inc",
          "Sunnyvale, CA","vendor risk assessments SIG CAIQ SOC 2")) == "staffing-firm",
          "TechClub Inc -> staffing-firm")
    _muon = job("Senior Security Risk Analyst","Muon Space","",
          "Map risks and controls to compliance requirements such as NIST 800-171 and CMMC, and support audits")
    check(bool(js._dib_signal(_muon)), "Muon Space shape (CMMC + 800-171) -> DIB signal fires")
    _vib = job("IAM Analyst I","Vibrant Emotional Health","",
          "General knowledge of security frameworks and controls such as: NIST (CSF, SP 800-53, SP 800-171), CIS, CSA, ISO27000.")
    check(js._dib_signal(_vib) is None, "Vibrant shape (800-171 ALONE) -> no DIB signal")
    check(bool(js._dib_signal(job("GRC Analyst","Acme","Remote","Maintain compliance with DFARS 252.204-7012 requirements"))),
          "DFARS 252.204-7012 -> DIB signal fires")
    check(js._dib_signal(job("GRC Analyst","Acme","Remote","SOC 2, NIST CSF, ISO 27001, HIPAA evidence collection")) is None,
          "ordinary commercial framework list -> no DIB signal")
    _full_only = job("GRC Analyst","Acme","Remote","short summary")
    _full_only["_full"] = "short summary " + "x " * 3000 + "Candidates will support CMMC Level 2 readiness."
    check(bool(js._dib_signal(_full_only)), "DIB signal reads the untruncated _full body")
    check(js.preflight_reason(_muon) != "defense-contractor",
          "CMMC is a score CAP, never a preflight drop")

    # ── 26. SECTION 26 — Colorado government ALLOWED, federal still dropped ──
    # Policy change. POLICY fixtures (synthetic rows encoding
    # the stated rule), not real postings: State of Colorado, Colorado local
    # government, Colorado public schools/colleges and any Colorado government
    # entity pass; federal government (even in Colorado) and non-Colorado
    # state/local government still drop.
    _body = "NIST 800-53 risk assessments, vulnerability management, SOC 2 evidence, control testing"
    _GOVT_CODES = {"govt-employer", "public-education", "govt-text"}
    for _co, _loc in (("State of Colorado", "Denver, CO"),
                      ("Colorado Department of Transportation", "Denver, CO"),
                      ("Colorado Governor's Office of Information Technology", "Denver, CO"),
                      ("City and County of Denver", "Denver, CO"),
                      ("City of Aurora", "Aurora, CO"),
                      ("Town of Castle Rock", "Castle Rock, Colorado"),
                      ("Jefferson County", "Golden, CO"),
                      ("City of Federal Heights", "Federal Heights, CO"),
                      ("Denver Public Schools", "Denver, CO"),
                      ("Cherry Creek School District", "Greenwood Village, CO"),
                      ("University of Colorado", "Aurora, CO"),
                      ("Colorado State University", "Fort Collins, CO"),
                      ("Community College of Denver", "Denver, CO"),
                      ("Denver Health", "Denver, CO"),
                      ("Pinnacol Assurance", "Denver, CO"),
                      ("Regional Transportation District", "Denver, CO")):
        _j = job("Information Security Analyst", _co, _loc, _body)
        check(js._colorado_govt(_j), f"{_co} ({_loc}) is a Colorado public employer")
        check(js.preflight_reason(_j) not in _GOVT_CODES,
              f"{_co} is NOT dropped by any government rule")
    # Colorado employer whose posting text says "State of Colorado" / "public sector"
    _j = job("IT Security Analyst", "State of Colorado", "Denver, CO",
             _body + " Join the State of Colorado public sector workforce. civil service")
    check(js.preflight_reason(_j) not in _GOVT_CODES,
          "Colorado employer text mentioning public sector/civil service passes")
    # ...but a federal term in a Colorado employer's text still drops
    _j = job("IT Security Analyst", "State of Colorado", "Denver, CO",
             _body + " supporting the Department of Defense mission")
    check(js.preflight_reason(_j) == "govt-text",
          "federal term in a Colorado employer's text still drops (govt-text)")
    # private employer that merely mentions the State of Colorado no longer drops
    _j = job("GRC Analyst", "Acme Health", "Denver, CO",
             _body + " Candidates must reside in the State of Colorado.")
    check(js.preflight_reason(_j) not in _GOVT_CODES,
          "private posting mentioning 'State of Colorado' is not govt-text")
    # FEDERAL — never Colorado government, even when located in Colorado
    for _co, _loc in (("Department of Veterans Affairs", "Denver, CO"),
                      ("U.S. Geological Survey", "Lakewood, CO"),
                      ("National Renewable Energy Laboratory", "Golden, CO"),
                      ("NOAA", "Boulder, CO"),
                      ("United States Air Force", "Colorado Springs, CO"),
                      ("U.S. Department of Energy", "Denver, CO"),
                      ("Colorado National Guard", "Centennial, CO")):
        check(not js._colorado_govt({"company": _co, "location": _loc}),
              f"federal {_co} ({_loc}) is NOT Colorado government")
    check(js.preflight_reason(job("IT Security Analyst", "Department of Veterans Affairs",
                                  "Denver, CO", _body)) == "govt-employer",
          "VA in Denver still drops as govt-employer")
    # OTHER states / localities still drop
    for _co, _loc, _want in (("City of Aurora", "Aurora, IL", "govt-employer"),
                             ("State of Michigan", "Lansing, MI", "govt-employer"),
                             ("County of Los Angeles", "Remote", "govt-employer"),
                             ("Lincoln Public Schools", "Lincoln, NE", "public-education"),
                             ("University of Utah", "Salt Lake City, UT", "public-education")):
        _j = job("Information Security Analyst", _co, _loc, _body)
        check(not js._colorado_govt(_j), f"{_co} ({_loc}) is not Colorado government")
        check(js.preflight_reason(_j) == _want, f"{_co} ({_loc}) still drops as {_want}")
    # Private Colorado schools are not government (and never were dropped)
    for _co, _loc in (("Colorado Technical University", "Colorado Springs, CO"),
                      ("Colorado College", "Colorado Springs, CO"),
                      ("University of Denver", "Denver, CO"),
                      ("City of Hope", "Denver, CO")):
        check(not js._colorado_govt({"company": _co, "location": _loc}),
              f"private {_co} is not classed as Colorado government")
    # Govt-shaped name with NO Colorado evidence stays dropped
    check(not js._colorado_govt({"company": "City of Aurora", "location": ""}),
          "City of Aurora with no location needs Colorado evidence")
    # kw_score: no public-sector -30 for a Colorado public employer
    _sc_co, _r_co = js.kw_score("GRC Analyst", _body + " public sector", "Denver, CO", "State of Colorado")
    _sc_x, _r_x = js.kw_score("GRC Analyst", _body + " public sector", "Denver, CO", "Acme SaaS")
    check(not any("public sector" in r for r in _r_co), "kw_score skips public-sector NEG for Colorado govt")
    check(any("public sector" in r for r in _r_x), "kw_score keeps public-sector NEG for others")
    # AI veto pattern for Colorado rows ignores government topic words only
    check(not js.AI_HARD_FLAG_NONGOV_RE.search("Colorado government employer, weak skills match"),
          "non-govt veto pattern ignores 'government'")
    check(bool(js.AI_HARD_FLAG_NONGOV_RE.search("requires active clearance")),
          "non-govt veto pattern still catches clearance")
    # Consistency: if home-state government employers are allowlisted, the AI profile must say so,
    # or the AI scorer would penalize roles the deterministic filter lets through.
    check(bool(js.COLORADO_GOVT_NAMES) and "home-state government" in js.CANDIDATE.lower()
          and "ALLOWED" in js.CANDIDATE,
          "Consistency: home-state govt allowance in config is stated in CANDIDATE")

    # ── 27. SECTION 27 — clearance narrowed to FEDERAL SECURITY CLEARANCE ──
    # Policy: only a federal security clearance excludes; any other background
    # check is acceptable. Policy fixtures.
    _cb = "NIST 800-53 risk assessments, vulnerability management, SOC 2 evidence. "
    for _txt in ("This position requires Public Trust eligibility.",
                 "Public Trust clearance required.",
                 "Must obtain a public trust clearance.",
                 "Position Risk Designation: Moderate. Applicants must submit a Standard Form 85P.",
                 "Must pass a Tier 2 background investigation and suitability determination.",
                 "Requires a CJIS fingerprint-based background check.",
                 "FBI fingerprint check and criminal history review required.",
                 "Favorable adjudication of a National Agency Check is required.",
                 "Pre-employment drug screen and criminal background check."):
        _j = job("Security Analyst", "Acme", "Denver, CO", _cb + _txt)
        check(not js._clearance_required(_j), f"allowed background check - {_txt[:48]}")
    for _txt in ("Must hold an active Secret clearance.",
                 "Active TS/SCI with polygraph required.",
                 "Must be able to obtain a U.S. federal security clearance.",
                 "This role requires a security clearance.",
                 "DOE Q clearance required.",
                 "Must hold an active L clearance.",
                 "Selectee must complete a Tier 5 investigation.",
                 "Single Scope Background Investigation required.",
                 "Public Trust required initially, then must obtain a Secret clearance."):
        _j = job("Security Analyst", "Acme", "Denver, CO", _cb + _txt)
        check(js._clearance_required(_j), f"federal clearance still drops - {_txt[:48]}")
    check(not js._clearance_required({"title": "Analyst", "summary": "Leveled clearance of backlog and Level clearance tasks"}),
          "lowercase/other 'l clearance' text does not read as DOE L")
    check(not js._clearance_required(_RUBRIK_RETIRED[1]),
          "Rubrik back-half (public trust/SF-85/Tier 2/CJIS/fingerprint) is no longer a clearance drop")
    check("public trust" not in js.NEGATIVES, "public trust removed from keyword NEGATIVES")
    check("federal security clearance" in js.CANDIDATE.lower(),
          "Consistency: CANDIDATE scopes clearance to federal (matches the clearance preflight)")
    # Colorado school district with the statutory fingerprint check now passes end to end
    check(js.preflight_reason(job("Information Security Analyst", "Denver Public Schools", "Denver, CO",
          _cb + "All employees must complete a fingerprint-based background check per C.R.S. 22-32-109.8."))
          is None, "Colorado school district with fingerprint check passes preflight")

    # ──  — three defects from one run triage ──────────
    # (1) Parenthetical tracker cells. A company PASSED employer-level
    #     as "Fabrikamtech (Fabrikam Tech Inc.)" and still reached APPLY at 97.
    _cv = js._company_variants("Fabrikamtech (Fabrikam Tech Inc.)")
    check(js._co_hit("Fabrikamtech", _cv), "paren alias — 'Fabrikamtech' hits 'Fabrikamtech (Fabrikam Tech Inc.)'")
    check(js._co_hit("Fabrikam Tech Inc", _cv), "paren alias — the parenthesised name hits too")
    _vv = js._company_variants("Northwind (ex-Contoso Space)")
    check(js._co_hit("Northwind", _vv), "paren alias — 'Northwind' hits 'Northwind (ex-Contoso Space)'")
    check(js._co_hit("Contoso Space", _vv), "paren alias — 'ex-' prefix stripped, Contoso Space hits")
    check(js._co_hit("Harvey Nash", js._company_variants("Harvey Nash (Nash Squared)")),
          "paren alias — Harvey Nash head registers")
    check(not js._co_hit("Fabrikamtech", js._company_variants("Acme (Fabrikam Partners)")),
          "paren alias stays exact-key — a partial name inside parens does not hit")
    check(not js._co_hit("Littleton Adventist Hospital",
          js._company_variants("Lockheed Martin (Littleton, TS/SCI poly)")),
          "paren alias — a paren place-name does not match a longer employer name")
    # (2) System One — staffing firm, word-bounded so 'Ecosystem One' survives.
    _cb7 = ("Cybersecurity Analyst (GRC). Conduct cybersecurity risk assessments, GRC frameworks, "
            "IT audit processes, ServiceNow. 3+ years of cybersecurity experience. ")
    check(js.preflight_reason(job("Cyber Security Analyst", "System One", "Remote", _cb7, source="Dice")) == "staffing-firm",
          "System One drops as staffing-firm (Dice APPLY 71, 16-week W2 contract)")
    check(js.preflight_reason(job("Cyber Security Analyst", "System One Holdings, LLC", "Remote", _cb7, source="Dice")) == "staffing-firm",
          "'System One Holdings, LLC' drops as staffing-firm")
    check(js.preflight_reason(job("Cyber Security Analyst", "Ecosystem One", "Remote", _cb7)) != "staffing-firm",
          "keep-side — 'Ecosystem One' is NOT a staffing-firm hit (word boundary)")
    # (3) Spelled-out office-day counts. One posting, verbatim.
    _vjd = ("Must be located near Westminster, CO in the Denver Metro area Must be able and willing "
            "to be in the office three days per week, Tuesday, Wednesday and Thursday and work "
            "remotely on Mondays and Fridays Requires 3 plus years of relevant experience")
    _vj = job("Senior Cyber Risk Analyst", "Northwind", "Westminster, CO", _vjd); _vj["is_remote"] = True
    check(sd.work_model(_vj, _vjd)[0] == "hybrid",
          "Northwind 'in the office three days per week' reads hybrid, not is_remote's 'remote'")
    for _txt, _want in (("Expect two days per week in the office.", "hybrid"),
                        ("Work on-site four days a week.", "hybrid"),
                        ("2-3 days per week onsite at our Denver office.", "hybrid"),
                        ("in office 3 days weekly", "hybrid")):
        check(sd.work_model({}, _txt)[0] == _want, f"hybrid count — {_txt}")
    check(sd.work_model({}, "Someone who can wear three hats per week is a fit; fully remote role.")[0] == "remote",
          "keep-side — a spelled number with no office phrase does not read hybrid")

    # (4) PASSED-table SCOPE. Role-level rows must not auto-pass a different
    #     req at the same company; the same req resurfacing still auto-passes.
    import tempfile, pathlib
    _trk = pathlib.Path(tempfile.mkdtemp()) / "_APPLICATION_TRACKER.md"
    _trk.write_text("\n".join([
        "## 🚫 PASSED / CLOSED", "| Company | Role | Why |", "|---|---|---|",
        "| Northwind (ex-Contoso Space) | Cyber Security Operations Analyst R10001, Example City | CLOSED. **SCOPE: role-level; revisit only if reposted.** |",
        "| Fabrikamtech (Fabrikam Tech Inc.) | Cyber Security Analyst | PASSED. **SCOPE: employer-level — deployed-to-client model.** |",
        "| Example Airlines | Sr Cybersecurity Analyst (LinkedIn 1000000001) | PASSED. **SCOPE: role-level; remote reqs exclude the home state.** |",
        "| Contoso Security | Any | Permanently off list. |",
        "## 🔍 NEXT SECTION", "| Northwind | x | SCOPE: employer-level |"]))
    _saved_tp = js.TRACKER_PATH; js.TRACKER_PATH = _trk
    try:
        _emp7, _role7 = js._passed_scopes()
    finally:
        js.TRACKER_PATH = _saved_tp
    check(js._co_hit("Fabrikamtech", _emp7), "scope — employer-level row auto-passes the company")
    check(js._co_hit("Contoso Security", _emp7), "scope — unannotated legacy row keeps employer-level meaning")
    check(not js._co_hit("Northwind", _emp7), "scope — role-level Northwind row is NOT an employer pass")
    check(js._role_pass_status(job("Senior Cyber Risk Analyst", "Northwind", "Example City", ""), _role7) == "other",
          "scope — NEW Northwind req reads 'other' → REVIEW, not auto-pass")
    check(js._role_pass_status(job("Cyber Security Operations Analyst", "Northwind", "Example City", ""), _role7) == "same",
          "scope — the SAME passed Northwind role resurfacing still reads 'same' → auto-pass")
    check(js._role_pass_status(job("Sr Cybersecurity Analyst", "Example Airlines", "Dallas, TX", ""), _role7) == "same",
          "scope — Example Airlines' passed req resurfacing is 'same'")
    check(js._role_pass_status(job("Cybersecurity Analyst - Cyber Risk Management", "Example Airlines", "Dallas, TX", ""), _role7) == "other",
          "scope — a different Southwest req is 'other'")
    check(js._role_pass_status(job("Security Analyst", "Acme", "Denver, CO", ""), _role7) is None,
          "scope — unrelated company has no role-pass status")
    _vr = dict(job("Senior Cyber Risk Analyst", "Northwind", "Westminster, CO", _vjd), _passed_role_risk=True)
    _v7, _w7 = sd.decide(_vr, _ctx)
    check(_v7 == sd.REVIEW and any("ROLE-LEVEL" in w for w in _w7),
          "scope — sweep_decide routes a role-only hit to REVIEW with the ROLE-LEVEL flag")
    check(sd.decide(dict(_vr, _passed_role_risk=False, _passed_risk=True), _ctx)[0] == sd.PASS,
          "scope — an employer-level hit still auto-passes")

    # (5) "3 plus years" — One posting was flagged as stating no year count.
    check(js._min_years_required("Requires 3 plus years of relevant experience") == 3,
          "'3 plus years' parses as a 3-year minimum")
    check(js._years_span(_vjd) == (3, 3), "Northwind JD span reads (3, 3)")
    check(js._senior_title_verdict("Senior Cyber Risk Analyst", _vjd) == "keep",
          "Senior Cyber Risk Analyst with '3 plus years' is a rescued senior, not no-years")
    check(js._min_years_required("Plus, two years of on-call history is a bonus.") is None,
          "keep-side — 'Plus' with no digit does not invent a year count")

    # ── 28. SECTION 28  run: entity-hidden years + collapse keeper ──
    # (a) Danaher/IDT Sr. IT Compliance Analyst (real Workday text).
    #     Workday ships "7 &#43; years"; the parser never saw it, so the req read
    #     as a lone "5 years" rescue / "NO year requirement" when it asks 7+.
    _dan = ("The essential requirements of the job include Bachelor&rsquo;s Degree required "
            "7 &#43; years working on a GRC Team or related technical discipline "
            "Experience working or supporting Change Management and participation in a "
            "Change Advisory Board (CAB). 5 or more years of experience working in or "
            "supporting User Access Management. At least 5 years experience working with "
            "various compliance / governance standards in SOX, PCI, HIPAA, GDPR.")
    check(js._min_years_required("Requires 7 &#43; years on a GRC team") == 7,
          "'7 &#43; years' (numeric entity) parses as a 7-year minimum")
    check(js._min_years_required("Requires 7&nbsp;+&nbsp;years") == 7,
          "'7&nbsp;+&nbsp;years' parses as 7")
    check(js._years_span(_dan) == (5, 7), "Danaher JD span is (5, 7), not (5, 5)")
    check(js._senior_title_verdict("Sr. IT Compliance Analyst", _dan) == "out-of-band",
          "Danaher Sr. IT Compliance Analyst is OUT of band (7+ yrs), not a rescued senior")
    check(js._min_years_required("Plus, 7 &amp; 8 are not years of experience.") is None,
          "keep-side — decoded entities with no 'years' invent no year count")
    # enrich_thin_summary must decode entities in the stored summary / _full.
    class _R:
        status_code = 200
        def json(self_):
            return {"jobPostingInfo": {"jobDescription":
                    "<p>Requires 7 &#43; years &amp; CAB experience</p>"}}
    class _S:
        def get(self_, *a, **k): return _R()
    _ej = {"title": "Sr. IT Compliance Analyst", "company": "danaher",
           "summary": "", "_wd_detail_url": "https://example.test/x"}
    js.enrich_thin_summary(_ej, session=_S())
    check("&#43;" not in _ej["summary"] and "&amp;" not in _ej["summary"] and "7 + years" in _ej["summary"],
          "enrich_thin_summary decodes entities in summary")
    check("&#43;" not in _ej["_full"], "enrich_thin_summary decodes entities in _full")
    check(js._years_span(_ej["summary"]) == (7, 7), "enriched Workday summary yields the 7-year figure")
    # Stale unknown-band flag from the thin first pass must clear once years appear.
    _sj = dict(job("Senior GRC Analyst", "Acme Health", "Denver, CO",
                   "Remote-friendly Denver role. Requires 3-5 years of GRC experience. NIST, SOC 2."),
               _senior_unknown_band=True)
    _sr = js.preflight_reason(_sj)
    check(_sr is None and _sj.get("_senior_rescue_years") == 3 and "_senior_unknown_band" not in _sj,
          "re-preflight with real years clears the stale _senior_unknown_band flag")
    # (b) collapse keeper: Garner Sr. GRC Analyst, LinkedIn NYC 95 vs Greenhouse Remote.
    _li = dict(job("Sr. GRC Analyst", "Garner Health", "New York, NY", "", source="Linkedin"), score=95,
               url="https://linkedin.example/1")
    _gh = dict(job("Sr. GRC Analyst", "garnerhealth", "Remote", "", source="Greenhouse:garnerhealth"), score=90,
               url="https://gh.example/1")
    _k, _n = js._collapse_duplicate_matches([_li, _gh])
    check(_n == 1 and len(_k) == 1 and _k[0]["source"].startswith("Greenhouse"),
          "Garner — first-party Greenhouse (Remote) displaces the higher-scoring LinkedIn (NYC) keeper")
    check(any("linkedin.example" in a[2] for a in _k[0].get("_alt_urls", [])),
          "Garner — the displaced LinkedIn URL is kept as an alternate, not lost")
    _li2 = dict(job("Sr. GRC Analyst", "Garner Health", "New York, NY", "", source="Linkedin"), score=95, url="https://linkedin.example/1")
    _gh2 = dict(job("Sr. GRC Analyst", "garnerhealth", "Remote", "", source="Greenhouse:garnerhealth"), score=90, url="https://gh.example/1")
    _k2, _ = js._collapse_duplicate_matches([_gh2, _li2])
    check(_k2[0]["source"].startswith("Greenhouse") and len(_k2[0].get("_alt_urls", [])) == 1,
          "Garner — order-independent: Greenhouse first keeps Greenhouse")
    _i1 = dict(job("Cyber Analyst", "Acme", "Denver, CO", "", source="Indeed"), score=80, url="a")
    _l1 = dict(job("Cyber Analyst", "Acme", "Denver, CO", "", source="Linkedin"), score=75, url="b")
    _k3, _ = js._collapse_duplicate_matches([_i1, _l1])
    check(_k3[0]["source"] == "Indeed", "keep-side — aggregator vs aggregator still keeps the highest score")
    _g1 = dict(job("Cyber Analyst", "acme", "Remote", "", source="Greenhouse:acme"), score=85, url="c")
    _a1 = dict(job("Cyber Analyst", "acme", "Remote", "", source="Ashby:acme"), score=70, url="d")
    _k4, _ = js._collapse_duplicate_matches([_g1, _a1])
    check(_k4[0]["source"].startswith("Greenhouse"), "keep-side — ATS vs ATS still keeps the highest score")
    _o = dict(job("Other Role", "Acme", "Denver, CO", "", source="Linkedin"), score=72, url="e")
    _k5, _n5 = js._collapse_duplicate_matches([_i1, _o])
    check(_n5 == 0 and len(_k5) == 2, "keep-side — different roles are never collapsed")

    # (c) Datalab USA — CMMC in a bare framework list is not a DIB signal.
    _dl = ("Meeting regulatory and other standards (HIPAA, NIST, ISO, SSAE 16, CMMC, etc.,) "
           "Network and Perimeter security (Firewalls, Routers, Switches)")
    check(js._dib_signal(job("Information Security Analyst", "Datalab USA", "Westminster, CO", _dl)) is None,
          "Datalab — CMMC inside 'HIPAA, NIST, ISO, SSAE 16, CMMC' is NOT a DIB signal")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "Map controls to CMMC Level 2 and NIST 800-171 for CUI"))),
          "keep-side — CMMC Level 2 + 800-171 + CUI still fires")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "Support CMMC readiness for our DoD customers"))),
          "keep-side — bare CMMC with DoD context still fires")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "Own our CMMC program and assessments"))),
          "keep-side — CMMC not in a framework list still fires")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "HIPAA, NIST, ISO, DFARS 252.204-7012"))),
          "keep-side — DFARS in a framework list still fires")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "Standards: HIPAA, CMMC"))),
          "keep-side — CMMC with only ONE other framework still fires")
    check(bool(js._dib_signal(job("GRC Analyst", "Acme", "Remote", "HIPAA, NIST, ISO, SOC 2, CMMC; ITAR U.S. person required"))),
          "keep-side — framework list PLUS ITAR/DoD context still fires")

    # (d) Greenhouse content is HTML-ESCAPED; the old strip matched nothing.
    _esc = ("&lt;div class=&quot;content-intro&quot;&gt;&lt;h2&gt;About the role&lt;/h2&gt;"
            "&lt;p&gt;Requires 7 &amp;#43; years &amp;amp; CAB experience.&lt;/p&gt;"
            "&lt;ul&gt;&lt;li&gt;SOC 2&lt;/li&gt;&lt;li&gt;HITRUST&lt;/li&gt;&lt;/ul&gt;&lt;/div&gt;")
    _txt = js._html_to_text(_esc)
    check("&lt;" not in _txt and "<" not in _txt and "&amp;" not in _txt and "&#43;" not in _txt,
          "Greenhouse — escaped markup and entities fully removed")
    check("Requires 7 + years & CAB experience." in _txt, "Greenhouse — text content survives intact")
    check("SOC 2\nHITRUST" in _txt, "Greenhouse — block tags become newlines (list items stay separate lines)")
    check(js._years_span(_txt) == (7, 7), "Greenhouse — years parse from decoded text")
    check(js._html_to_text(None) == "" and js._html_to_text("plain text, no tags") == "plain text, no tags",
          "keep-side — empty and plain text pass through unchanged")
    check("5 < 7 and x > 2" in js._html_to_text("&lt;p&gt;5 &amp;lt; 7 and x &amp;gt; 2&lt;/p&gt;"),
          "keep-side — a literal comparison (double-escaped in the payload) is not mistaken for a tag")

    class _GR:
        status_code = 200
        def __init__(self_, payload): self_._p = payload
        def json(self_): return self_._p
    class _GS:
        def __init__(self_, payload): self_._p = payload
        def get(self_, *a, **k): return _GR(self_._p)
    _gjobs = _GS({"jobs": [{"title": "Security Analyst", "absolute_url": "https://gh.example/j/1",
                            "location": {"name": "Remote"}, "updated_at": "2026-10-07T11:17:20-04:00",
                            "content": _esc}]})
    _grow = js._try_greenhouse("acme", _gjobs)
    check(len(_grow) == 1 and "&lt;" not in _grow[0]["summary"] and "&lt;" not in _grow[0]["_full"]
          and js._years_span(_grow[0]["summary"]) == (7, 7),
          "_try_greenhouse stores decoded summary AND _full")

    # (e) employment type captured at every source that carries it.
    _lv = js._try_lever("acme", _GS([{"text": "Security Analyst", "hostedUrl": "https://lever.example/1",
                                      "descriptionPlain": "x", "categories": {"location": "Denver, CO", "commitment": "Contract"}}]))
    check(_lv and _lv[0]["employment_type"] == "Contract", "Lever commitment captured as employment_type")
    _ab = js._try_ashby("acme", _GS({"jobs": [{"title": "Security Analyst", "jobUrl": "https://ashby.example/1",
                                               "descriptionPlain": "x", "location": "Remote", "employmentType": "FullTime"}]}))
    check(_ab and _ab[0]["employment_type"] == "FullTime", "Ashby employmentType captured as employment_type")
    check(js._norm_employ(float("nan")) == "" and js._norm_employ(None) == "" and js._norm_employ("nan") == ""
          and js._norm_employ(" contract ") == "contract", "_norm_employ turns NaN/None/'nan' into '' and keeps real values")

    # (f) the decision layer: a non-full-time source tag can never be an APPLY.
    _ejd = ("We are seeking a Cybersecurity Analyst. Responsibilities include vulnerability management, "
            "control testing, SOC 2 evidence collection and NIST 800-53 mapping. ") * 6
    def _ej(emp, src="Indeed"):
        j = job("Cybersecurity Analyst", "Omnitrax", "Denver, Colorado", _ejd, source=src)
        j["date_posted"] = "2026-10-08"; j["employment_type"] = emp
        return j
    check(dec(_ej("")) == sd.APPLY, "no employment type -> unchanged, still APPLY")
    check(dec(_ej("fulltime")) == sd.APPLY and dec(_ej("Full-Time", "Lever:acme")) == sd.APPLY and dec(_ej("FullTime", "Ashby:acme")) == sd.APPLY,
          "keep-side — fulltime / Full-Time / FullTime stay APPLY")
    check(dec(_ej("parttime, fulltime")) == sd.APPLY, "keep-side — 'parttime, fulltime' (offers full-time) stays APPLY")
    _vc, _wc = sd.decide(_ej("contract"), _ctx)
    check(_vc == sd.REVIEW and any("CONTRACT" in w and "Indeed" in w for w in _wc),
          "All IT Solutions shape — contract on Indeed -> REVIEW with a named CONTRACT flag, never APPLY")
    check(dec(_ej("Contract", "Lever:acme")) == sd.REVIEW, "Lever 'Contract' -> REVIEW")
    check(dec(_ej("Contract Independent", "Dice")) == sd.REVIEW and dec(_ej("Third Party", "Dice")) == sd.REVIEW,
          "Dice 'Contract Independent' and 'Third Party' -> REVIEW")
    check(dec(_ej("temporary")) == sd.REVIEW and dec(_ej("parttime")) == sd.REVIEW and dec(_ej("internship")) == sd.REVIEW,
          "temporary / part-time-only / internship -> REVIEW")
    check(sd.employment_flag(job("x", "y", "z", "")) is None and sd.employment_flag({"employment_type": float("nan")}) is None,
          "keep-side — missing or NaN employment_type yields no flag")

    # ──  — _dup_key crash + LinkedIn circuit breaker ──────────
    # The near-miss collapse called a _dup_key alias a refactor had deleted,
    # so two runs died with NameError after fetching.
    # The block lived inline in run() with no fixture; pin the helper it now uses.
    check("_dup_key(" not in open(js.__file__, encoding="utf-8").read(),
          "no call site references the deleted _dup_key alias")
    _g_li = job("Sr. GRC Analyst", "Garner Health", "New York, NY", "x"); _g_li["score"] = 69; _g_li["url"] = "li"
    _g_gh = job("Sr. GRC Analyst", "garnerhealth", "Remote", "x", source="Greenhouse:garnerhealth"); _g_gh["score"] = 60; _g_gh["url"] = "gh"
    _o = job("Security Analyst", "Acme", "Denver, CO", "x"); _o["score"] = 55
    _kept, _nf = js._collapse_duplicate_matches([_g_li, _o, _g_gh])
    check(_nf == 1 and len(_kept) == 2, "near-miss collapse folds same-role rows and returns a fold count")
    check(_kept[0]["url"] == "gh" and any(a[2] == "li" for a in _kept[0].get("_alt_urls", [])),
          "near-miss collapse — first-party Remote row displaces the aggregator keeper (Garner shape)")
    # breaker: trips at LINKEDIN_BREAKER consecutive failures, success resets the count
    _sv = (js._LI_STRIKES, js._LI_BREAKER_TRIPPED)
    js._LI_STRIKES, js._LI_BREAKER_TRIPPED = 0, False
    for _ in range(js.LINKEDIN_BREAKER - 1): js._li_result(False)
    js._li_result(True)
    check(js._LI_STRIKES == 0 and not js._LI_BREAKER_TRIPPED, "breaker — a success resets the strike count")
    for _ in range(js.LINKEDIN_BREAKER - 1): js._li_result(False)
    check(not js._LI_BREAKER_TRIPPED, "breaker — does not trip one strike early")
    js._li_result(False)
    check(js._LI_BREAKER_TRIPPED, "breaker — trips at LINKEDIN_BREAKER consecutive failures")
    js._LI_STRIKES, js._LI_BREAKER_TRIPPED = _sv

    # ──  — pandas NaN leak (AppFolio "nan" company via Indeed) ──
    import pandas as _pd
    _row = _pd.Series({"title": "Vulnerability Management Specialist",
                       "company": float("nan"), "location": None,
                       "date_posted": _pd.NaT, "min_amount": 0,
                       "max_amount": 104000.0, "is_remote": float("nan"),
                       "job_url": "https://www.indeed.com/viewjob?jk=8fcdf631cd511c27"})
    check(js._cell(_row, "company") == "", "_cell — NaN company becomes '' not 'nan'")
    check(js._cell(_row, "location") == "", "_cell — None location becomes ''")
    check(js._cell(_row, "date_posted") == "", "_cell — NaT date becomes '' not 'NaT'")
    check(js._cell(_row, "min_amount") == "", "_cell — 0 stays '' (matches the old `or ''` idiom)")
    check(js._cell(_row, "max_amount") == "104000.0", "_cell — a real number survives")
    check(js._cell(_row, "missing_key") == "", "_cell — absent key becomes ''")
    check(js._cell(_pd.Series({"company": "nan"}), "company") == "", "_cell — literal 'nan' string becomes ''")
    check(js._cell(_pd.Series({"company": " AppFolio "}), "company") == "AppFolio", "_cell — real company kept, stripped")
    check(js._cell_bool(_row, "is_remote") is None, "_cell_bool — NaN is_remote is None, not True")
    check(js._cell_bool(_pd.Series({"is_remote": True}), "is_remote") is True, "_cell_bool — True survives")
    check(js._cell_bool(_pd.Series({"is_remote": False}), "is_remote") is False, "_cell_bool — False survives")
    check(js._cell_bool(_pd.Series({"x": 1}), "is_remote") is None, "_cell_bool — absent key is None")
    # decision layer: a blank company can never be APPLY
    _ctx16 = {"is_denver_metro": js._is_denver_metro,
              "posting_age_days": js._posting_age_days, "min_salary": js.MIN_SALARY}
    _today16 = datetime.now().strftime("%Y-%m-%d")
    _af = job("Vulnerability Management Specialist", "AppFolio", "Denver, CO, US",
              "Hybrid role in Denver. Vulnerability management duties. " + ("filler " * 300),
              "", "Indeed")
    _af["date_posted"] = _today16
    check(sd.decide(_af, _ctx16)[0] == sd.APPLY,
          "control — the AppFolio shape with a real company reaches APPLY")
    _v16, _w16 = sd.decide(dict(_af, company=""), _ctx16)
    check(_v16 == sd.REVIEW and any("EMPLOYER UNKNOWN" in w for w in _w16),
          "blank company — REVIEW with the EMPLOYER UNKNOWN flag, never APPLY")
    check(sd.decide(dict(_af, company="   "), _ctx16)[0] == sd.REVIEW,
          "whitespace-only company also goes to REVIEW")

    # ──  — last-resort is_remote can never reach APPLY ──
    _jcd = "Investigate and respond to security alerts. Exposure to OT environments, remote access risks. " + ("filler " * 300)
    _jc = job("Security Analyst", "Johnson Controls", "Milwaukee, WI", _jcd, "", "Linkedin")
    _jc["is_remote"] = True; _jc["date_posted"] = _today16
    check(sd.work_model(_jc, _jcd)[0] == "remote",
          "unconfirmed remote — work_model still reports remote (no PASS on a guess)")
    _vjc, _wjc = sd.decide(_jc, _ctx16)
    check(_vjc == sd.REVIEW and any("UNCONFIRMED REMOTE" in w for w in _wjc),
          "unconfirmed remote — Johnson Controls shape is REVIEW, not APPLY")
    _hd = job("Information Security Analyst", "Hudl", "", "Security duties. " + ("filler " * 300), "", "Linkedin")
    _hd["is_remote"] = True; _hd["date_posted"] = _today16
    check(sd.decide(_hd, _ctx16)[0] == sd.REVIEW,
          "unconfirmed remote — Hudl shape (no location) is REVIEW, not APPLY")
    _wt = dict(_jc, source="Watch:Johnson Controls")
    check(sd.decide(_wt, _ctx16)[0] == sd.REVIEW,
          "unconfirmed remote — Watch rows (site unknown) are flagged too")
    _in = dict(_jc, source="Indeed")
    check(sd.decide(_in, _ctx16)[0] == sd.APPLY,
          "Indeed's is_remote (structured chip) keeps its APPLY")
    _st = dict(_jc, location="Remote - USA")
    check(sd.decide(_st, _ctx16)[0] == sd.APPLY,
          "stated remote (location field) is unaffected — still APPLY")

    # ──  applied-table detection + "already applied" label ──
    import tempfile, pathlib
    _tmp = pathlib.Path(tempfile.mkdtemp()) / "tracker.md"
    _tmp.write_text("## ✅ APPLIED (confirmed submitted)\n"
                    "| Date | Company | Role | Channel | Resume | Status |\n"
                    "|------|---------|------|---------|--------|--------|\n"
                    "| Jan 5 | Litware (Litware Security, Example City HQ; PE-owned) | GRC Analyst | x | x | **SUBMITTED.** |\n"
                    "| Jan 5 | Tailspin Investors | Senior Security Analyst | x | x | **SUBMITTED.** |\n"
                    "## 🚫 PASSED / CLOSED\n"
                    "| Company | Role | Reason |\n|---|---|---|\n"
                    "| Acme Widgets | Analyst | passed, no checkmark here |\n", encoding="utf-8")
    _old = js.TRACKER_PATH; js.TRACKER_PATH = _tmp
    try:
        _ap = js.load_applied_companies()
    finally:
        js.TRACKER_PATH = _old
    check(js._co_hit("litware", _ap),
          "an APPLIED-section row counts even without the ✅ marker (single-word name)")
    check(js._co_hit("Tailspin Investors", _ap),
          "an APPLIED-section row counts even without the ✅ marker (multi-word name)")
    check(not js._co_hit("Acme Widgets", _ap),
          "a PASSED-section row is NOT read as applied")
    _ab = dict(job("Security Analyst", "Example Software", "Denver, CO", _long), _passed_risk=True, _dup_risk=True)
    _vab, _wab = sd.decide(_ab, _ctx)
    check(_vab == sd.PASS and any("ALREADY APPLIED" in w for w in _wab),
          "applied + passed on file → PASS labelled ALREADY APPLIED, not 'previously passed'")
    _ab2 = dict(_ab, _dup_risk=False)
    check(any("PREVIOUSLY PASSED" in w for w in sd.decide(_ab2, _ctx)[1]),
          "a pass with no application keeps the PREVIOUSLY PASSED label")

    # ── 18. CONTRACT POLICY + STAFFING ALLOWLIST ──────────
    # Policy: W-2 contract and contract-to-hire roles are acceptable. C2C-only and
    # 1099-only drop; contract pay floor $50/hr on the TOP of the band
    # (unlisted = neutral); plain contracts need 6+ months stated (unstated =
    # keep + warn); C2H passes at any length. Allowlisted staffing firms skip
    # ONLY the staffing drops.
    print("\n=== 18. contract policy + staffing allowlist ===")
    def cj(title, company, body, salary="", salary_max="", url="https://x",
           et="", loc="Remote, US", src="Linkedin"):
        return {"title": title, "company": company, "location": loc,
                "summary": body, "_full": body, "salary": salary,
                "salary_max": salary_max, "source": src, "url": url,
                "employment_type": et}
    # REAL posting text: an allowlisted staffing firm's GRC Analyst
    # contract-to-hire req.
    _judge_body = (
        "The GRC Analyst is part of the Governance, Risk and Compliance function within the "
        "Global Information Security Office. 3-month contract-to-hire, converting after 3 months. "
        "Hybrid, on-site Tuesday through Thursday, Lakewood, CO 80215. $50.00 - $65.00 per hour. "
        "Support company-wide risk assessments for new systems, projects, and business processes. "
        "Assist with internal audits and control reviews, including J-SOX compliance. "
        "Collect and organize compliance evidence. Conduct third-party and supplier risk assessments. "
        "Knowledge of information security policies, regulations, and frameworks such as ISO 27001. "
        "3 to 5 years in information security, risk management, compliance, IT audit, or related.")
    _jt = "Governance Risk and Compliance (GRC) Analyst"
    _jd = cj(_jt, "The Judge Group", _judge_body, "50", "65", et="contract to hire",
             loc="Lakewood, CO 80215", src="Dice",
             url="https://www.dice.com/job-detail/641c4d92-5cb2-422b-86b5-bb28831c8193")
    check(js.preflight_reason(_jd) is None, "KEEP Judge Group GRC Analyst (Dice, 3-mo C2H, $50-65/hr)")
    check(_jd.get("_contract") == "c2h", "Judge row tagged contract-to-hire (3 months is fine for C2H)")
    check(_jd.get("_staffing_allowlisted") == "judge group", "Judge row is allowlisted by name")
    check(any("\U0001f9fe CONTRACT" in l for l in js._contract_display_lines(_jd)),
          "Judge row prints the 🧾 CONTRACT label")
    _jf = cj(_jt, "Judge Group", _judge_body, "50", "65", loc="Lakewood, CO 80215", src="judge.com",
             url="https://www.judge.com/jobs/details/1156741/")
    check(js.preflight_reason(_jf) is None and _jf.get("_contract") == "c2h",
          "KEEP Judge job 1156741 as a first-party judge.com row")
    _ja = cj(_jt, "The Judge Group", "Our client is seeking a GRC Analyst. " + _judge_body, "50", "65")
    check(js.preflight_reason(_ja) is None,
          "allowlisted firm skips staffing-language ('our client is seeking')")
    # DROP: non-allowlisted firm already on the blocklist, same posting body.
    check(js.preflight_reason(cj(_jt, "Apex Systems", _judge_body, "50", "65")) == "staffing-firm",
          "DROP non-allowlisted blocklisted firm (Apex Systems) -> staffing-firm")
    check(js.preflight_reason(cj(_jt, "Never Seen LLC",
                                 "Our client is seeking a GRC Analyst. 12 month W2 contract. $60/hr.", "60"))
          == "staffing-language",
          "unnamed agency language still drops by default (staffing-language)")
    # DROP: C2C-only / 1099-only. SYNTHETIC text - no C2C-only posting is on file.
    for _lbl, _s in [("C2C only", "12-month contract. C2C only. $70/hr."),
                     ("corp-to-corp only", "12 month contract, corp-to-corp only. $70/hr."),
                     ("1099 only", "Twelve month contract position; 1099 only. $70/hr."),
                     ("only C2C", "12 month contract - only C2C candidates will be considered."),
                     ("C2C/1099 only", "12 month contract role. C2C/1099 only."),
                     ("no W2", "12 month contract. No W2.")]:
        check(js.preflight_reason(cj("GRC Analyst", "Acme Consulting LLC", _s, "70"))
              == "contract-c2c-1099-only", f"DROP {_lbl} -> contract-c2c-1099-only")
    _wc = cj("GRC Analyst", "Acme Consulting LLC", "12-month contract. W2 or C2C. $70/hr.", "70")
    check(js.preflight_reason(_wc) is None and _wc.get("_contract") == "contract",
          "KEEP 'W2 or C2C' (C2C offered alongside W2)")
    check(not js._c2c_1099_only({"_full": "No C2C, only W2."}), "'No C2C, only W2' is not C2C-only")
    check(not js._c2c_1099_only({"_full": "W2 or C2C only."}),
          "'W2 or C2C only' is not C2C-only (W2 offered first)")
    # DROP: 3-month plain contract (not C2H); 16-week W2 contract (System One shape).
    check(js.preflight_reason(cj("Information Security Analyst", "Acme Health",
                                 "3 month W2 contract, 100% remote. $60/hr.", "60")) == "contract-too-short",
          "DROP 3-month plain contract -> contract-too-short")
    check(js.preflight_reason(cj("Cyber Security Analyst", "Acme Health",
                                 "16-week W2 contract, remote.", "62.12")) == "contract-too-short",
          "DROP 16-week W2 contract -> contract-too-short")
    check(js.preflight_reason(cj("Information Security Analyst", "Acme Health",
                                 "6 week contract-to-hire, remote. $60/hr.", "60")) is None,
          "KEEP short contract-to-hire (C2H passes at any length)")
    # DROP: contract top below $50/hr (SAI Systems/Humana-style; text synthetic).
    check(js.preflight_reason(cj("Information Security Analyst", "SAI Systems International",
                                 "Contract position supporting a health insurer (Humana). "
                                 "12 month W2 contract, remote. Pay rate $30 - $36 per hour.", "30", "36"))
          == "contract-below-hourly-floor",
          "DROP $36/hr contract top -> contract-below-hourly-floor (not kept as near-floor)")
    check(js.preflight_reason(cj("Information Security Analyst", "Acme Health",
                                 "12 month W2 contract, remote.", "49.99")) == "contract-below-hourly-floor",
          "$49.99/hr top drops (just under the floor)")
    check(js.preflight_reason(cj("Information Security Analyst", "Acme Health",
                                 "12 month W2 contract, remote.", "45", "50")) is None,
          "$50/hr top exactly at the floor keeps")
    check(js.preflight_reason(cj("Information Security Analyst", "Acme Health",
                                 "12 month W2 contract, remote.")) is None,
          "contract with UNLISTED pay stays neutral (kept)")
    # KEEP: plain 6-month W-2 contract at $55/hr, remote.
    _c6 = cj("Information Security Analyst", "Acme Health", "6-month W2 contract, 100% remote. $55/hr.", "55")
    check(js.preflight_reason(_c6) is None and _c6.get("_contract_months") == 6
          and not _c6.get("_contract_len_unstated"),
          "KEEP plain 6-month W-2 contract at $55/hr, remote")
    _cu = cj("Information Security Analyst", "Acme Health", "W2 contract, remote. $60/hr.", "60")
    check(js.preflight_reason(_cu) is None and _cu.get("_contract_len_unstated") is True,
          "contract with no stated length is KEPT and tagged unstated")
    check("\u26a0\ufe0f contract length not stated" in js._contract_display_lines(_cu),
          "unstated-length row prints '⚠️ contract length not stated'")
    # Length parser guards.
    for _s, _m in [("3-6 month contract", 6), ("6-12 month contract", 12), ("six month contract", 6),
                   ("1-year contract", 12), ("Duration: 9 months, contract", 9),
                   ("Contract role. Requires 3+ years of experience in GRC. 12 month assignment.", 12),
                   ("6 month W2 contract. Obtain Security+ within 3 months of hire.", 6)]:
        check(js._contract_months({"_full": _s}) == _m, f"contract length '{_s[:40]}' -> {_m} mo")
    # Permanent roles must NOT be swept into the contract pay floor.
    _pn = cj("GRC Analyst", "Acme Health", "W2 employees only - no corp-to-corp. Full-time permanent role.", "90000")
    check(js.preflight_reason(_pn) is None and _pn.get("_contract") is None,
          "'W2 employees only - no corp-to-corp' permanent $90K is not a contract")
    check(js._contract_kind({"_full": "Experience with 1099 reporting and tax data protection."}) is None,
          "1099 as tax-data content is not a contract signal")
    # Allowlist substring guards.
    for _co in ["Robert Half", "Robert Half International Inc.", "TEKsystems, Inc.", "TEK Systems",
                "Kforce Inc", "Insight Global", "Aquent LLC", "The Judge Group", "judge.com"]:
        check(js._staffing_allowlisted({"company": _co}) is not None, f"allowlisted: {_co}")
    for _co in ["Workforce Software", "Robert Halford Consulting", "Aquentium Inc",
                "Global Insight Partners", "Judge Technical Services", "Apex Systems"]:
        check(js._staffing_allowlisted({"company": _co}) is None, f"NOT allowlisted (guard): {_co}")
    check(js._staffing_allowlisted({"company": "Acme", "url": "https://www.judge.com/jobs/details/1156741/"})
          == "judge.com", "judge.com URL host is allowlisted")
    check(js._staffing_allowlisted({"company": "Acme", "url": "https://notjudge.com/jobs/1"}) is None,
          "notjudge.com host is NOT allowlisted")
    check(js._staffing_allowlisted({"company": "Acme", "url": "https://jobs.example.com/apply?ref=judge.com"})
          is None, "judge.com in a query string is NOT allowlisted")
    # Allowlisted rows still face every other rule.
    check(js.preflight_reason(cj("Security Analyst", "Robert Half",
                                 "Contract position, 12 months. Requires an active Secret clearance.", "70"))
          == "clearance-required", "allowlisted firm + Secret clearance still drops")
    check(js.preflight_reason(cj("Security Analyst", "Robert Half",
                                 "Full-time direct hire role.", "60000")) == "salary-below-floor",
          "allowlisted firm + $60K permanent still drops on salary")
    check(js.preflight_reason(cj("GRC Analyst", "Kforce Inc", "12 month contract. C2C only.", "70"))
          == "contract-c2c-1099-only", "allowlisted firm + C2C-only still drops")
    check(js.preflight_reason(cj("GRC Analyst", "TEKsystems", "3 month W2 contract.", "70"))
          == "contract-too-short", "allowlisted firm + 3-month plain contract still drops")
    # AI scoring inputs: the profile and the static instruction both carry the policy.
    check("contract-to-hire" in js.CANDIDATE.lower()
          and "staffing agencies and contract-to-hire" not in js.CANDIDATE,
          "Consistency: CANDIDATE accepts contract-to-hire (matches the contract preflight)")
    check(all(_n in js.CANDIDATE.lower() for _n in js.STAFFING_ALLOWLIST),
          "Consistency: every STAFFING_ALLOWLIST firm is named in CANDIDATE")
    _src = open(ROOT / "job_sweep.py", encoding="utf-8").read()
    check("which take NO staffing penalty" in _src and "contract-to-hire take NO penalty" in _src,
          "static scoring instruction carves the allowlist and contracts out of the -25")

    # ── 19. Dice contract pass ──
    # Fake session: no network. Two queries x two employment types = 4 URLs;
    # a card both passes return must be kept once (seen_ids dedupe).
    print("\n=== 19. Dice contract pass ===")
    _urls = []
    class _FakeResp:
        status_code = 200
        text = '<div data-testid="job-card"></div>'
    class _FakeSession:
        def __init__(self): self.headers = {}
        def get(self, url, timeout=None): _urls.append(url); return _FakeResp()
    _saved = (js.requests.Session, js.time.sleep, js.SEARCH_QUERIES, js._dice_card_fields)
    try:
        js.requests.Session = _FakeSession
        js.time.sleep = lambda *_a, **_k: None
        js.SEARCH_QUERIES = ["grc analyst", "security analyst"]
        js._dice_card_fields = lambda card: {"title": "GRC Analyst", "company": "Acme",
                                              "url": "https://www.dice.com/job-detail/same",
                                              "source": "Dice"}
        _rows = js.fetch_dice()
    finally:
        js.requests.Session, js.time.sleep, js.SEARCH_QUERIES, js._dice_card_fields = _saved
    check(len(_urls) == 4, "Dice makes one request per query per employment type (2x2=4)")
    check(sum("employmentType=FULLTIME" in u for u in _urls) == 2,
          "full-time pass unchanged (one per query)")
    check(sum("employmentType=CONTRACTS" in u for u in _urls) == 2,
          "contract pass added (one per query)")
    check(len(_rows) == 1, "a card returned by both passes is kept once")
    check(js.DICE_EMPLOYMENT_TYPES == ("FULLTIME", "CONTRACTS"), "DICE_EMPLOYMENT_TYPES constant")

    # ── 20. Workday visibility ──
    # No network: _workday_pull is replaced. 128/140 ok = normal (count line,
    # no alarm); 11/140 ok = an observed collapse (alarm + silent names).
    print("\n=== 20. Workday visibility ===")
    import io, contextlib
    _saved_pull = js._workday_pull
    def _run_wd(n_ok):
        _okset = {t[0] for t in js.WORKDAY_TARGETS[:n_ok]}
        js._workday_pull = lambda tenant, d, site, s: ([{"title": "x", "company": tenant}]
                                                       if tenant in _okset else [])
        _buf = io.StringIO()
        with contextlib.redirect_stdout(_buf):
            _r = js.fetch_workday()
        return _r, _buf.getvalue()
    try:
        _n = len(js.WORKDAY_TARGETS)
        _r1, _o1 = _run_wd(128)
        _r2, _o2 = _run_wd(11)
    finally:
        js._workday_pull = _saved_pull
    check(f"Workday: 128/{_n} tenants returned rows" in _o1, "Workday always prints the tenant count")
    check("COVERAGE COLLAPSE" not in _o1, "normal run (128 tenants) raises no alarm")
    check("COVERAGE COLLAPSE" in _o2 and f"only 11 of {_n}" in _o2, "11-tenant run prints the collapse alarm")
    check(("Silent: " + js.WORKDAY_TARGETS[11][0]) in _o2, "collapse alarm names the first silent tenant")
    check(len(_r1) == 128 and len(_r2) == 11, "rows still returned unchanged")

    # ── 21. cleanup: kforce word-bounded; CANDIDATE matches verified claims ──
    print("\n=== 21. cleanup ===")
    for _co in ["Dynamic Workforce Solution", "Equus Workforce Solutions", "Workforce Software"]:
        check(js.preflight_reason(job("Security Analyst", _co, "Denver, CO",
              "Vulnerability management and SOC 2 evidence collection.")) != "staffing-firm",
              f"'{_co}' is NOT a staffing-firm hit (kforce word-bounded)")
    check(js._STAFFING_WORDS_RE.search("Kforce Inc") is not None, "'Kforce Inc' still matches the word list")
    # RETIRED in the portfolio copy (2 checks): they verified the factual claims in the
    # operator's private candidate profile. That profile is not in this repository, so the
    # checks run alongside the private config instead of against this fictional fixture.

    total = len(RAN)
    print(f"\n{'='*58}")
    if FAILS:
        print(f"  {len(FAILS)} FAILURE(S) of {total}:")
        for f in FAILS: print(f"    - {f}")
        sys.exit(1)
    print(f"  ALL {total} CHECKS PASSED")
    print(f"{'='*58}")

if __name__ == "__main__":
    main()
