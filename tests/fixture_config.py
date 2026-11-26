"""Regression-harness configuration.

These are the policy values the fixtures in test_sweep_filters.py were
verified against (salary and contract floors, home-metro rules, staffing
allowlist, title/keyword lists). Candidate profile, source lists and the
tracker path are fictional stand-ins: no fixture depends on their real
contents. The harness always loads this file, never a private config.
"""
import re
from pathlib import Path

CANDIDATE = """
FIXTURE CANDIDATE (fictional, test use only): security / GRC analyst.
Policy stated to the AI scorer (must agree with the deterministic filters):
- Government employers are excluded, except home-state government employers, which are ALLOWED.
- Only a federal security clearance requirement disqualifies a role.
- W-2 contract-to-hire roles are acceptable.
- Allowlisted staffing firms are acceptable: Judge Group, Robert Half, TEKsystems (TEK Systems), Kforce, Insight Global, Aquent.
"""
SEARCH_QUERIES = ["grc analyst", "security analyst"]
ATS_BOARDS = [("example-co", "greenhouse"), ("example-co", "lever")]
WORKDAY_TARGETS = [(f"exampletenant{i:02d}", "wd1", "External") for i in range(1, 141)]
# 140 entries: the Workday-visibility fixtures model 128/140 (normal) and 11/140 (collapse).
COMPANY_WATCH = ["Example Corp", "Sample Industries"]
TRACKER_PATH = None

MIN_SALARY        = 80000  # raised from 70000. Gate REWRITTEN to

SALARY_NEAR_FLOOR_RATIO = 0.85          # 0.85 x $80,000 = $68,000

CONTRACT_MIN_HOURLY = 50

CONTRACT_MIN_MONTHS = 6

LOCATIONS    = ["Denver, CO", "Remote"]

DENVER_METRO_RE = re.compile(
    r"\b(denver|aurora|lakewood|arvada|westminster|thornton|centennial|littleton"
    r"|englewood|golden|wheat\s+ridge|commerce\s+city|northglenn"
    r"|greenwood\s+village|edgewater|federal\s+heights|sheridan|glendale"
    r"|dupont|bow\s+mar|cherry\s+hills|greenwood|dtc|denver\s+tech\s+center"
    r"|inverness"
    # district / business-park names postings use instead of a city — all
    # inside the line (Panorama = Centennial, Dry Creek light rail).
    r"|panorama|central\s+park|stapleton|cherry\s+creek|belmar|southglenn"
    r"|denver\s+west)\b",
    re.I)

DENVER_METRO_BORDER_RE = re.compile(
    r"\b(lone\s+tree|highlands\s+ranch|ken\s+caryl|meridian"
    r"|arapahoe\s+county|jefferson\s+county|douglas\s+county|adams\s+county)\b",
    re.I)

WORKDAY_HOME_STATE_RE = re.compile(r"\bcolorado\b|\bCO\b|denver|boulder|lakewood|aurora", re.I)

STAFFING_ALLOWLIST = ["judge group", "robert half", "teksystems", "tek systems",
                      "kforce", "insight global", "aquent"]

STAFFING_ALLOWLIST_DOMAINS = ["judge.com", "roberthalf.com", "teksystems.com",
                              "kforce.com", "insightglobal.com", "aquent.com"]

TARGET_TITLES = [
    "cybersecurity analyst","information security analyst",
    "security operations analyst","soc analyst","vulnerability analyst",
    "grc analyst","cyber security analyst","it security analyst",
    "security analyst","compliance analyst","risk analyst",
    # Market synonyms of the same band now get full title
    # credit instead of the +25 partial. Substring match means "security
    # specialist" also hits information/cyber security specialist, and
    # "risk analyst" above already hits IT/cyber/third-party risk analyst.
    "security specialist","cybersecurity specialist",
    "vulnerability management","third party risk","third-party risk",
    "cyber defense analyst","threat analyst","threat detection",
    "incident response analyst",
    # "information assurance" LOOKS inconsistent: it was deliberately
    # dropped from SEARCH_QUERIES  as a DoD/federal-lineage title,
    # yet it still grants title credit here. That asymmetry is CORRECT and must
    # not be "tidied up". We do not go LOOKING for the phrase (it returns federal
    # and cleared work), but when a commercial employer happens to use it we still
    # want the row: a commercial "Cyber Information Assurance Analyst" title
    # matches NOTHING else in this list — verified — so removing this entry
    # would score a real in-lane role at zero title credit. Measured volume is 2 rows in 15 runs, both harmless.
    "information assurance",
    "infosec analyst","cyber analyst","grc specialist",
    "security compliance","it compliance analyst",
    # "Information Security Officer" title band gets full
    # title-match credit, same tier as GRC/InfoSec Analyst (see SEARCH_QUERIES
    # note above for rationale).
    "information security officer","associate information security officer",
    "it security officer",
    # Same additions as SEARCH_QUERIES above, for scoring credit.
    "iam analyst","identity and access management analyst",
    "it audit analyst","security audit analyst",
    "cyber risk analyst","tprm analyst",
    "governance, risk and compliance analyst",
]

TIER1 = [
    "nist rmf","nist csf","cis controls","nessus","tenable","qualys",
    "vulnerability management","siem","splunk","elk","elastic",
    "mitre att&ck","incident response","soc 2","iso 27001","grc",
    "governance risk","third party risk","fedramp","audit readiness",
    "control testing","iam","identity and access","cysa","cissp","cism",
]

TIER2 = [
    "risk assessment","gap analysis","compliance","hipaa","pci",
    "zero trust","access control","policy","vulnerability","threat",
    "monitoring","log analysis","firewall","cloud security",
    "governance","audit","controls","vanta","drata","servicenow",
]

SECTOR_PRIORITY = [
    "hospital","health system","healthcare","health plan","health insurer",
    "medical center","clinic","health tech","healthtech",
    "bank","credit union","financial services","fintech","insurer","insurance",
    "asset management","wealth management","capital markets",
]

NEGATIVES = [
    "senior director","vp of","vice president","ciso",
    "clearance required","top secret","ts/sci","secret clearance",  # public trust deliberately not listed
    # "public sector" was missing entirely; a "GRC Analyst – Public
    # Sector" posting scored highest (81/100) of the whole batch despite your
    # standing rule excluding all government/public-sector roles.
    "public sector","municipal government","county government","federal agency",
    "lockheed","raytheon","booz allen","leidos","saic","mantech",
    "northrop","general dynamics","l3harris",
    "skillbridge","skill bridge","dod skillbridge",
    "shift work","night shift","rotating shift",
    "germany","austria","united kingdom","australia","india",
    "c2c","corp to corp","staffing agency",
    # Banking/securities REGULATORY compliance keeps scoring as InfoSec
    # GRC. Passed on Westerra (Reg Z/RESPA/ECOA), Optum Bank vendor mgmt, Western
    # Alliance TPRM (deposit ops/loan admin), and Populus Wealth — which scored 83/100,
    # the highest of its batch, while requiring Series 7/24/66. Penalty rather than a
    # hard drop so a bank's actual InfoSec roles still come through.
    "series 7","series 24","series 63","series 65","series 66","finra","broker-dealer",
    "broker dealer","reg z","regulation z","respa","ecoa","fair lending","bsa/aml",
    "anti-money laundering","deposit operations","loan administration","loan servicing",
    "underwriting","mortgage",
    # ERP-specific GRC (cf. YETI SAP GRC Analyst: SoD analysis across
    # S/4 HANA, ARM/ARA/EAM/UAR modules — a different discipline from NIST/FedRAMP GRC).
    "sap grc","segregation of duties","s/4 hana","s/4hana","sap security",
    # Bare "N years" strings were tried here first and REVERTED:
    # substring matching cannot tell "9 years required" from the upper bound of
    # "4-6 years", so an in-band role took the full -30 (73 -> 43).
    # Replaced by _min_years_required() below, which parses the MINIMUM.
    # Required tooling the candidate cannot defend, surfaced by Sutter VME III
    # REVERTED. This block was the cause of the "fewer and worse
    # results" regression. NEGATIVES applies a flat -30 and BREAKS on the first
    # match, so a JD that merely MENTIONS one of these tools lost 30 points —
    # and these are mainstream tools that appear in exactly the target
    # roles, not niche disqualifiers:
    #   tenable.io/.sc/one  -> vulnerability management, a core target lane
    #   bitsight, securityscorecard -> third-party risk ratings, named in most
    #                          TPRM JDs, a target lane
    #   archer, rsa archer, hyperproof -> the most common enterprise GRC
    #                          platforms; nearly any GRC Analyst JD names one
    # "securityscorecard" was self-contradictory outright: it is ALSO a target
    # employer in ATS_BOARDS, so the script watched the company while docking 30
    # points from any posting that named it.
    # The block was added to suppress ONE false positive (Sutter VME III) and
    # cost a whole lane to do it. A -30 also drops jobs out of the gray-zone
    # enrichment window, so affected postings never got a JD fetch and could
    # never recover. Tool-stack mismatch is a judgment for ai_score(), which
    # reads the full JD, not for a substring penalty.
    # "servicenow vulnerability response" left out too — same reasoning.
    # Non-US / offshore markers below are unaffected and stay: those are
    # genuine location disqualifiers, not skills.
    "brazil","philippines","singapore","poland","romania","costa rica",
    "colombia","mexico city","shanghai","hong kong","japan","malaysia",
]

COLORADO_GOVT_NAMES = [
    "state of colorado","denver health","pinnacol","regional transportation district",
    "rtd denver","rtd-denver","denver water","denver international airport",
    "city and county of denver","city & county of denver","city and county of broomfield",
    "colorado pera","connect for health colorado","colorado housing and finance",
    "e-470","metro water recovery","collegeinvest","denver public library",
    "denver public schools","jeffco public schools","jeffco schools","cherry creek school",
    "douglas county school","boulder valley school","aurora public schools","adams 12",
    "st. vrain valley","st vrain valley","poudre school","littleton public schools",
    "academy district 20","mapleton public schools","westminster public schools",
    "brighton 27j","school district 27j","colorado springs school district",
    "university of colorado","cu boulder","cu denver","cu anschutz","cu system",
    "colorado school of mines","university of northern colorado",
    "western colorado university","fort lewis college","auraria","colorado state university",
    "metropolitan state university of denver","msu denver","colorado mesa university",
    "adams state university","colorado mountain college","colorado community college system",
    "community college of denver","community college of aurora","front range community college",
    "red rocks community college","arapahoe community college","pikes peak state college",
    "aims community college","pueblo community college","colorado judicial",
]
