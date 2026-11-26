"""Sample configuration: every value here is FICTIONAL.

Copy this file to config.py (git-ignored) and replace the values with your own.
job_sweep.py loads, in order: $JOB_SWEEP_CONFIG, then config.py, then this file.
"""
import re

# --- Candidate profile: plain-language text given to the AI scorer --------
CANDIDATE = """
SAMPLE CANDIDATE (fictional): Alex Example, security analyst in Example City.
Targets security and GRC analyst roles. Replace this block with your own profile.
"""

# --- What to search for, and where ----------------------------------------
SEARCH_QUERIES = ["security analyst", "grc analyst"]
LOCATIONS = ["Example City, ST", "Remote"]

# --- Sources polled directly (placeholders: replace with real values) -----
ATS_BOARDS = [("example-company", "greenhouse"), ("example-company", "lever")]  # (board slug, provider)
WORKDAY_TARGETS = [("exampletenant", "wd1", "External")]                       # (tenant, data center, site)
COMPANY_WATCH = ["Example Corp"]                                              # employers to flag on any posting

# --- Optional application tracker (markdown file); None disables it -------
TRACKER_PATH = None

# --- Pay floors ------------------------------------------------------------
MIN_SALARY = 75000               # annual salary floor
SALARY_NEAR_FLOOR_RATIO = 0.85   # pay at or above this share of the floor is flagged, not dropped
CONTRACT_MIN_HOURLY = 45         # contract roles: minimum hourly rate
CONTRACT_MIN_MONTHS = 6          # contract roles: minimum duration

# --- Home metro: on-site and hybrid roles must match ----------------------
# (Names keep their original form for compatibility; the rules are generic.)
DENVER_METRO_RE = re.compile(r"\b(example\s+city|sampletown|testville)\b", re.I)
DENVER_METRO_BORDER_RE = re.compile(r"\b(far\s+suburb)\b", re.I)   # edge-of-commute towns
WORKDAY_HOME_STATE_RE = re.compile(r"\bexample\s+state\b", re.I)    # home-state match on Workday rows

# --- Home-state government employers allowed despite the public-sector exclusion
COLORADO_GOVT_NAMES = []         # empty = no exceptions

# --- Staffing firms allowed through the staffing filter -------------------
STAFFING_ALLOWLIST = ["example staffing"]
STAFFING_ALLOWLIST_DOMAINS = ["staffing.example.com"]

# --- Tooling the candidate lacks: named to the AI scorer as a skills cap ---
TOOLING_GAPS = ["Example Cloud Platform", "ExampleEDR"]   # empty list = no cap

# --- Keyword scoring ------------------------------------------------------
TARGET_TITLES = ["security analyst", "information security analyst", "grc analyst",
                 "compliance analyst", "soc analyst"]
TIER1 = ["nist 800-53", "soc 2", "iso 27001"]                                   # strongest signals
TIER2 = ["risk assessment", "vulnerability management", "incident response"]  # supporting signals
SECTOR_PRIORITY = ["healthcare", "finance"]                                   # preferred sectors
NEGATIVES = ["senior director", "principal", "clearance required"]            # penalized terms
