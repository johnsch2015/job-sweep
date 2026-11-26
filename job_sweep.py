#!/usr/bin/env python3
"""
job_sweep.py — On-demand job sweep
Run: python3 job_sweep.py [--fresh] [--noscore] [--verify]

  --fresh    ignore seen_jobs cache (re-score everything)
  --noscore  keyword scoring only, no Claude API calls
  --verify   health-check every ATS/Workday board, report dead slugs, exit

No loop. No email. No background process. Candidate profile, filters and
thresholds live in config.py (see config.example.py).
"""
import sys, json, re, time, os, hashlib, argparse, concurrent.futures
import html   # entity-decode JD text before parsing year figures
import requests
import socket
# Hard guard against silent hangs: a JobSpy/LinkedIn socket read
# with no timeout blocked a --fresh run for 20+ min at zero CPU (the 90s
# executor timeout fired, but ThreadPoolExecutor's shutdown then joined the
# hung worker thread forever). Any socket op now errors after 30s instead of
# hanging; the script's own requests calls keep their explicit timeouts.
socket.setdefaulttimeout(30)
from datetime import datetime, timedelta
from bs4 import BeautifulSoup   # Dice HTML poller
from pathlib import Path
# DECISION LAYER. See sweep_decide.py for the full rationale.
# Short version: every ambiguous signal in this file resolves to "cap, don't
# drop", which left the user re-reading each JD by hand only to pass on it.
# sweep_decide
# spends the evidence already in hand and returns APPLY / REVIEW / PASS.
# Kept in its own module so the decision rules are independently testable and
# so this file's scoring behaviour is untouched by them.
import sweep_decide

try:
    import anthropic as _anthropic; ANTHROPIC_AVAILABLE = True
except ImportError:
    ANTHROPIC_AVAILABLE = False
    print("⚠️  anthropic not found — Claude scoring disabled.")

try:
    from jobspy import scrape_jobs; JOBSPY_AVAILABLE = True
except ImportError:
    JOBSPY_AVAILABLE = False
    print("⚠️  jobspy not found — JobSpy sources disabled.")

def _load_dotenv(path=None):
    path = path or (Path(__file__).parent / "files" / ".env")
    if not path.exists(): return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip())
_load_dotenv()

def _load_config():
    """Load the run configuration by file path, in priority order:
    $JOB_SWEEP_CONFIG, then config.py (private, git-ignored), then
    config.example.py (fictional sample values)."""
    import importlib.util
    here = Path(__file__).parent
    env = os.getenv("JOB_SWEEP_CONFIG")
    paths = [Path(env).expanduser()] if env else [here / "config.py", here / "config.example.py"]
    for p in paths:
        if p.is_file():
            spec = importlib.util.spec_from_file_location("job_sweep_config", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod, p
    raise SystemExit("job_sweep: no config found (looked for: "
                     + ", ".join(str(p) for p in paths) + ")")

CFG, CONFIG_PATH = _load_config()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL      = "claude-haiku-4-5-20251001"
SEEN_JOBS_FILE    = Path(__file__).parent / "files" / "seen_jobs_v6.json"
# CROSS-RUN role recurrence. seen_jobs_v6.json hashes URLs, and the same req
# syndicated to a different metro carries a DIFFERENT LinkedIn id, so URL dedup
# never sees it and the within-run collapse only spans one run. One req was
# observed printing four times in a single day across three metros with no
# duplicate warning. This store remembers (company, title) -> where/when it has surfaced before.
SURFACED_ROLES_FILE = Path(__file__).parent / "files" / "surfaced_roles.json"
SURFACED_WINDOW_DAYS    = 30   # flag a recurrence seen within this window
SURFACED_RETENTION_DAYS = 60   # prune the store past this
# ══════════════════════════════════════════════════════════════════════
# ANTHROPIC API BUDGET PAUSE.
# If the API usage limit is reached, set AI_PAUSED_UNTIL to the date access
# returns. The sweep keeps running keyword-only until then.
#
# Why a DATE and not just --noscore: --noscore has to be remembered on every
# invocation, and a scheduled or forgotten run would otherwise fire 200-400
# doomed API calls. ai_score() already swallows its own exceptions and returns
# (None, error) so nothing crashes — but the Anthropic SDK retries with backoff
# before raising, so an over-quota run burns minutes waiting on failures that
# cannot succeed. Skipping the stage outright is both faster and honest.
#
# This AUTO-RESUMES. On that date the flag flips back with no edit required —
# no follow-up to remember, and no risk of the sweep running keyword-only for
# weeks because nobody undid a manual switch.
AI_PAUSED_UNTIL = "2026-09-01"    # "YYYY-MM-DD": AI scoring resumes ON this date (local date); a past date = not paused

def _ai_paused():
    if not AI_PAUSED_UNTIL:
        return False
    try:
        return datetime.now().date() < datetime.strptime(AI_PAUSED_UNTIL, "%Y-%m-%d").date()
    except Exception:
        return False       # a malformed date must never silently disable scoring

AI_SCORING_ENABLED = not _ai_paused()

# MIN_SCORE moves with it, and the number is not arbitrary — it is this file's
# own pre-AI floor. The note below says 62 was the right floor when the
# CANDIDATE block was thin and under-described the candidate, so real matches
# landed in the near-miss band. Keyword-only scoring is exactly that condition again:
# measured across 683 scored rows, the AI rationale was the LEADING (higher)
# signal on 53% of them, so removing it pushes roughly half the corpus down a
# few points. Holding 70 with no AI would quietly convert real matches into
# near-misses — the precise failure the raise to 70 was reversing.
MIN_SCORE         = 70 if AI_SCORING_ENABLED else 62
_MIN_SCORE_AI_ON  = 70  # Raised from 62. The 62 floor was set when the
                        # CANDIDATE block was thin and under-described the candidate, so real
                        # matches landed in the near-miss band. With depth calibration,
                        # tooling exclusions, and the physical-security/banking-reg
                        # filters in place, 62-69 is now mostly genuine misses.
NEAR_MISS_SHOW    = 10  # console cap; full list always dumped to files/
# FRESHNESS (historical): a 7-day hard drop once lived here. Roughly half the
# pipeline publishes no date at all — Rippling/Greenhouse/Lever/Ashby rows
# frequently print no age line — and treating undated as stale would gut the
# direct-ATS boards, which are FIRST-PARTY feeds and the freshest source there
# is. Undated postings PASS and are flagged at print time to be dated by hand.
# NEAR-FLOOR SALARY: a band whose TOP lands just under the floor is a row worth
# seeing and judging by hand — the floor is a walk-away number, not an
# application filter. Before the JD-body salary parser shipped these arrived
# unlisted and surfaced; afterwards they vanished silently.
# So: within this ratio of the floor, CAP into the near-miss band with a named
# reason instead of dropping - the same treatment non-Denver locations get.
SALARY_NEAR_FLOOR_RATIO = CFG.SALARY_NEAR_FLOOR_RATIO
MAX_POSTING_AGE_DAYS = 7   # RETIRED — NO LONGER A DROP. Kept only so
                           # existing references resolve. The hard freshness cut
                           # was removed from preflight_reason(); see the retired
                           # block there for why. Age is a soft score signal only.

MIN_SALARY = CFG.MIN_SALARY
                           # read the TOP of a posted range (see _sal_num / preflight_reason
                           # below): drop only when a role cannot pay enough at any point.
                           # A band that merely STARTS low survives and is left to scoring.
                           # CAVEAT: salary_max is populated by JobSpy + Dice only, so on
                           # other sources `top` falls back to the bottom number and the gate
                           # does read the low end. The floor cuts clearly-below-floor postings
                           # without discarding negotiable bands.
                           # Only applies when a salary is actually listed; unlisted still passes.
                           # The CANDIDATE block tells the scorer the same thing,
                           # so comp is not double-penalized in ranking. Keep the two in sync.
RESULTS_PER_QUERY = 50   # Was 20, then 35. Raised to widen recall: this cap applies to indeed+google
                         # ONLY (JOBSPY_SITES_FAST), which carry NO per-job fetch cost,
                         # so the increase is nearly free — no extra HTTP requests, just
                         # deeper pagination on an already-made query. Ordering within a
                         # JobSpy result set is not stable, so a relevant role can simply
                         # fall outside the top N on any given run (a missed-role
                         # post-mortem lesson).
WATCH_RESULTS = 60       # COMPANY_WATCH queries search one EMPLOYER
                         # ("<company> security"), so the result set is dominated by that
                         # employer's non-security openings. In one reproduced miss, the
                         # target "Cybersecurity Analyst" sat ~row 5 of 46 rows behind
                         # pharmacists, care coordinators and PM roles —
                         # comfortably past a 20-row cap. Watch queries need a deeper
                         # pull than keyword queries, not the same one.

# Duplicate-detection against the application tracker. Root cause: roles
# already applied to re-surfaced as "new" STRONG matches because a LinkedIn
# repost of a role already applied-to via
# its original Greenhouse/Workday link gets a different URL, and make_id()
# keys on title+company+url — so the seen-jobs cache never catches it. This
# doesn't silently drop anything (a same-company posting could be a genuinely
# different req); it flags company-level overlap for a by-hand check.
TRACKER_PATH = (Path(CFG.TRACKER_PATH).expanduser()
                if getattr(CFG, "TRACKER_PATH", None) else None)  # optional
_COMPANY_SUFFIXES = (" inc"," llc"," corp"," corporation"," technology",
                     " technologies"," group"," co"," holdings"," ltd")

def _normalize_company(name):
    n = re.sub(r"[^a-z0-9 ]", "", (name or "").lower()).strip()
    for suf in _COMPANY_SUFFIXES:
        if n.endswith(suf): n = n[:-len(suf)].strip()
    return n

# SAME EMPLOYER, TWO NAMES. One run carried the same req TWICE — once from
# Greenhouse under the ATS slug and once from LinkedIn under the brand name —
# and _role_key could not collapse them because the normalized strings differ.
# Both the within-run collapse and the cross-run SEEN BEFORE flag were blind
# to it, so one req burned two rows of the review budget and the weaker
# copy carried the worse geography. Keyed on the ALREADY-normalized form
# (lowercase, punctuation stripped, spaces removed) so callers need no change.
_COMPANY_ALIASES = {
    "abnormalai": "abnormalsecurity",
    "abnormal": "abnormalsecurity",
}

# float("nan") is TRUTHY in Python, so `if job.get("salary")` passed for every
# row whose salary came back NaN from the pandas frame and printed a literal
# "💰 nan" — it once appeared on 6 of 13 matches in a single run, reading as though a band were known when none was.
def _has_salary(job):
    s = job.get("salary")
    if s is None: return False
    txt = str(s).strip().lower()
    return txt not in ("", "nan", "none", "0", "0.0")

def _role_key(j):
    """Identity of a ROLE, not a posting: normalized company + title, no
    location. Shared by the within-run collapse and the cross-run recurrence
    check so both agree on what 'the same job' means."""
    co = _normalize_company(j.get("company", "")).replace(" ", "")
    co = _COMPANY_ALIASES.get(co, co)
    return (co + "|" +
            re.sub(r"[^a-z0-9]", "", str(j.get("title", "")).lower()))

# FIRST-PARTY ROW OUTRANKS AN AGGREGATOR ROW AS KEEPER. One req arrived twice:
# LinkedIn said "New York, NY" (hybrid) at 95 and the employer's own Greenhouse
# board said "Remote". The collapse kept the higher-scoring LinkedIn row, the
# decision layer auto-passed it as NON-DENVER HYBRID, and the Remote first-party
# row was hidden inside "also posted". Same lesson as a Workday record saying
# US - Remote while LinkedIn invented a county: when the employer's own record
# and an aggregator disagree, the employer's record wins.
# Deliberately narrow: the swap fires ONLY when the current keeper is an
# aggregator row and the newcomer is a direct-ATS row. Aggregator-vs-aggregator
# and ATS-vs-ATS still keep the highest score, exactly as before.
_FIRST_PARTY_SRC = ("greenhouse", "lever", "ashby", "smartrecruiters",
                    "rippling", "jobvite", "workday")

def _is_first_party_row(j):
    return str(j.get("source", "")).strip().lower().split(":")[0] in _FIRST_PARTY_SRC

def _collapse_duplicate_matches(matches):
    """Collapse same-role rows (score-sorted input). Returns (kept, n_folded).
    Highest score keeps, EXCEPT a direct-ATS row displaces an aggregator keeper."""
    kept, by_key = [], {}
    for j in matches:
        k = _role_key(j)
        cur = by_key.get(k)
        if cur is None:
            by_key[k] = j; kept.append(j); continue
        if _is_first_party_row(j) and not _is_first_party_row(cur):
            # newcomer becomes keeper; the old keeper and its alts fold under it
            j.setdefault("_alt_urls", []).extend(cur.get("_alt_urls", []))
            j["_alt_urls"].append((cur.get("source", ""), cur.get("location", ""), cur.get("url", "")))
            kept[kept.index(cur)] = j; by_key[k] = j
            continue
        cur.setdefault("_alt_urls", []).append(
            (j.get("source", ""), j.get("location", ""), j.get("url", "")))
    return kept, len(matches) - len(kept)

def load_surfaced():
    try:
        return json.loads(SURFACED_ROLES_FILE.read_text())
    except Exception:
        return {}

def save_surfaced(store):
    try:
        SURFACED_ROLES_FILE.parent.mkdir(parents=True, exist_ok=True)
        SURFACED_ROLES_FILE.write_text(json.dumps(store, indent=1))
    except Exception as e:
        print(f"  ⚠️  could not write {SURFACED_ROLES_FILE.name}: {e}")

# ATS SLUG NORMALIZATION. _normalize_company() preserves spaces, but direct-ATS
# rows carry the board SLUG as the company ("exampleco", "hims-and-hers"),
# never the display name. So a tracker row for "Example Co" normalized to
# "example co" and never matched the Greenhouse posting's "exampleco" — a
# submitted application drew NO duplicate flag, while Workday-sourced
# single-token names matched fine.
# Register and test BOTH the spaced and spaceless forms.
def _company_keys(name):
    n = _normalize_company(name)
    if not n: return set()
    keys = {n, n.replace(" ", "")}
    # APPLY _COMPANY_ALIASES HERE TOO. The map was added for the same
    # employer-two-names problem but wired only into _role_key(), so the
    # TRACKER path never saw it: an employer already applied to under one name
    # resurfaced under its other name as a fresh APPLY, unflagged.
    # Alias-expanding the key set fixes both directions at once
    # (tracker names the alias, posting names the canonical, or vice versa)
    # and adds no fuzzy matching — the map is explicit and hand-curated.
    canon = _COMPANY_ALIASES.get(n.replace(" ", ""))
    if canon: keys |= {canon, canon.replace(" ", "")}
    return keys

def _co_hit(name, keyset):
    """True if any normalized form of `name` appears in `keyset`."""
    return bool(_company_keys(name) & keyset)

# Tracker cells often name one employer several ways ("Parent Co / Brand",
# "Acquirer/Acquired"). Both parsers previously normalized the WHOLE cell into
# a single key, so neither half ever matched a real posting's company field
# and the row was invisible to dedup. Register the full string AND each part.
def _company_variants(cell):
    out = set()
    cell = re.sub(r"\*+", "", str(cell or "")).strip()
    if not cell: return out
    out |= _company_keys(cell)              # spaced + spaceless
    # PARENTHETICAL ALIASES. A tracker cell written as "Brand (Legal Name Inc.)"
    # normalized to a single combined key that no posting's company field will
    # ever equal — so an EMPLOYER-LEVEL pass never fired, and the same req kept
    # reaching the APPLY list. Register the head before the parenthesis and each
    # name inside it; "ex-"/"formerly" prefixes stripped.
    # Matching stays EXACT-key (_co_hit is set intersection), so a stray paren
    # word like a city name only matches a company literally named that.
    head = re.sub(r"\s*\(.*$", "", cell).strip()
    pieces = [cell] + ([head] if head and head != cell else []) + re.findall(r"\(([^)]*)\)", cell)
    for piece in pieces:
        piece = _PAREN_ALIAS_PREFIX_RE.sub("", piece.strip())
        for part in re.split(r"\s*(?:/|,| and | & )\s*", piece):
            part = part.strip()
            if len(part) < 3: continue          # skip initials/noise
            for k in _company_keys(part):
                if len(k) >= 3: out.add(k)
    return out

_PAREN_ALIAS_PREFIX_RE = re.compile(r"^(?:ex|formerly|fka|f/k/a|now)[-\s]+", re.I)

def load_applied_companies():
    """Parse the tracker's already-applied rows for company names, best-effort.
    Returns an empty set (never raises) if the tracker isn't reachable —
    this container has no filesystem access to iCloud, so this will
    typically no-op here and needs to run where the tracker actually lives.
    Was "✅ SUBMITTED" only, which missed a real application logged with
    status "Awaiting" (response pending), not the checkmark. "Awaiting" means the application was
    submitted and is awaiting a reply — still a real duplicate risk — so
    both markers now count."""
    try:
        if not TRACKER_PATH or not TRACKER_PATH.exists(): return set()
        out = set()
        # SECTION-AWARE. Rows logged in the APPLIED table without the ✅ marker
        # were skipped by a marker-only check and came back as REVIEW. Every
        # data row inside "## ✅ APPLIED" now counts whatever its wording;
        # the ✅+SUBMITTED / Awaiting markers still catch rows elsewhere.
        in_applied = False
        for line in TRACKER_PATH.read_text(encoding="utf-8").splitlines():
            st = line.strip()
            if st.startswith("## "):
                in_applied = st.startswith("## ✅ APPLIED")
                continue
            if "|" not in line: continue
            has_submitted_marker = "✅" in line and "SUBMITTED" in line.upper()
            has_awaiting_marker = re.search(r"\bAwaiting\b", line) is not None
            in_applied_row = in_applied and not set(st.replace("|","").strip()) <= set("-: ")
            if not (has_submitted_marker or has_awaiting_marker or in_applied_row): continue
            cells = [c.strip() for c in line.split("|")]
            if len(cells) < 3: continue
            company = cells[2] if cells[0] == "" else cells[1]
            for variant in _company_variants(company):
                out.add(variant)
        return out
    except Exception:
        return set()

# Dedup once checked only the Applied table, so every confirmed
# false-positive/dead-req in the "🚫 PASSED / CLOSED" table resurfaced
# unchanged in the very next sweep with zero new signal. This parses that
# section too, keyed the same way as load_applied_companies(), but flagged
# distinctly at print time ("PREVIOUSLY PASSED" vs "POSSIBLE DUPLICATE")
# since the reason is "already confirmed not a fit," not "already submitted."
# SCOPE IS READ, NOT IGNORED. PASSED rows carry an explicit "SCOPE: role-level"
# or "SCOPE: employer-level" note, but this loader once registered every row
# the same way and sweep_decide auto-PASSES any hit — so a ROLE-level pass
# silently killed every future req at that company. A "revisit only if
# reposted" note would have auto-passed the very repost it said to revisit,
# and a pass on one shift-work req would have banned every req at that employer.
# A company is an EMPLOYER pass if ANY of its rows lacks a role-level note
# (unannotated legacy rows keep their old, conservative meaning). A company
# whose rows are ALL role-level is a ROLE-ONLY pass: still flagged, routed to
# REVIEW, never auto-passed and never skipped for AI scoring.
_ROLE_SCOPE_RE = re.compile(r"\brole[-\s]level\b", re.I)
_EMPLOYER_SCOPE_RE = re.compile(r"\bemployer[-\s]level\b", re.I)

def _role_norm(s):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).split())

def _passed_scopes():
    """(employer_keys, {role_only_key: [normalized role cells]}) from the
    tracker PASSED / CLOSED table."""
    if not TRACKER_PATH or not TRACKER_PATH.exists(): return set(), {}
    emp, role = set(), {}
    in_passed_section = False
    for line in TRACKER_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("## 🚫 PASSED"):
            in_passed_section = True; continue
        if in_passed_section and line.strip().startswith("## "):
            break  # next section — stop
        if not in_passed_section or "|" not in line: continue
        cells = [c.strip() for c in line.split("|")]
        if len(cells) < 3: continue
        company = cells[1]
        if company in ("Company", "---------", "") or set(company) == {"-"}: continue
        role_only = bool(_ROLE_SCOPE_RE.search(line)) and not _EMPLOYER_SCOPE_RE.search(line)
        if role_only:
            for k in _company_variants(company):
                role.setdefault(k, []).append(_role_norm(cells[2]))
        else:
            emp.update(_company_variants(company))
    return emp, {k: v for k, v in role.items() if k not in emp}

def _role_pass_status(job, role_map):
    """None | 'same' | 'other' for a ROLE-ONLY passed company.
    'same' = the posting's title appears in a passed row's role cell, i.e. the
    exact req already read is resurfacing (several came back 2-3 runs
    running) — that stays an auto-pass. 'other' = a
    genuinely different req at a role-only company — flagged, REVIEW."""
    hits = [cell for k in _company_keys(job.get("company", "")) for cell in role_map.get(k, [])]
    if not hits: return None
    tn = _role_norm(job.get("title", ""))
    return "same" if tn and any(tn in cell for cell in hits) else "other"

def load_passed_companies():
    """EMPLOYER-level passes only (auto-PASS in sweep_decide)."""
    try:
        return _passed_scopes()[0]
    except Exception:
        return set()

def load_role_passed_companies():
    """ROLE-ONLY passes: {company_key: [role cells]} (see _role_pass_status)."""
    try:
        return _passed_scopes()[1]
    except Exception:
        return {}

# A req confirmed dead via direct fetch (404/"no longer exists") should stay
# dead across sweeps instead of resurfacing at the same score with no new
# information. Company-level dedup doesn't catch this — a different req at
# the same company should still surface — so this is a plain URL blacklist,
# seeded by hand whenever a fetch confirms a specific posting is gone.
DEAD_URLS_FILE = Path(__file__).parent / "files" / "dead_urls.json"
DEAD_URLS = {
    "https://statestreet.wd1.myworkdayjobs.com/job/Quincy-Massachusetts/Insider-Threat-Analyst_R-793933",
}
DEAD_URLS_CACHE = set()  # populated in main() via load_dead_urls(); passes_preflight reads this global

def load_dead_urls():
    urls = set(DEAD_URLS)
    try:
        if DEAD_URLS_FILE.exists():
            urls |= set(json.loads(DEAD_URLS_FILE.read_text()))
    except Exception:
        pass
    return urls

SEARCH_QUERIES = CFG.SEARCH_QUERIES
LOCATIONS = CFG.LOCATIONS
JOBSPY_SITES = ["indeed", "linkedin", "google"]  # zip_recruiter (403) & glassdoor (400) removed

# LINKEDIN DESCRIPTION FETCH. JobSpy's `linkedin_fetch_description` defaults to
# False and was never set, so every LinkedIn row arrived with an EMPTY
# description and was scored on its title alone. Measured across two
# independent sweeps: LinkedIn mean 48 / max 57, versus Workday 63 and
# Greenhouse 59 — LinkedIn was the single largest source of near-misses and
# structurally COULD NOT produce a match. An on-target remote healthcare
# "Cybersecurity Analyst" scored 53 on title alone with zero skill hits.
#
# The Workday-style enrichment stage can't fix this: LinkedIn/Indeed block
# scripted fetches at scale (ROBOTS_DISALLOWED), which is why enrich_thin_summary
# is Workday-only. JobSpy's own flag uses its internal LinkedIn session/pacing,
# so it is the only workable path.
#
# Cost control: the flag issues ONE EXTRA HTTP REQUEST PER LINKEDIN JOB. Applying
# it at RESULTS_PER_QUERY=35 across 47 queries x 2 locations would mean up to
# ~3,300 extra LinkedIn requests per sweep — near-certain rate-limiting (ZipRecruiter
# is already lost to a Cloudflare WAF). So LinkedIn is split into its OWN call with
# a lower result cap, while indeed+google keep the full 35 with no per-job fetch.
JOBSPY_SITES_FAST = ["indeed", "google"]   # full result count, no per-job fetch
JOBSPY_SITES_DESC = ["linkedin"]           # descriptions on, lower cap
LINKEDIN_RESULTS  = 32   # per query/location; each costs one extra HTTP request.
                         # Was 12, then 25. Raised MODERATELY, not to 50 alongside
                         # RESULTS_PER_QUERY, because this cap DOES cost one extra
                         # LinkedIn HTTP request per job (fetch_description=True) —
                         # the near-certain-rate-limiting risk noted above is real.
                         # LinkedIn produces most scored rows yet ran at a lower
                         # fraction of RESULTS_PER_QUERY than indeed/google, capping
                         # recall on the highest-yield source. Costs LinkedIn-pass
                         # runtime, deliberately traded for viable results.
LINKEDIN_TIMEOUT  = 200  # description fetches are slow; 90s was tuned for no-fetch
# LINKEDIN CIRCUIT BREAKER. One run hit LinkedIn 429s and EVERY LinkedIn call
# timed out: 510 min instead of ~150. The per-call timeout does not bound
# runtime — `with ThreadPoolExecutor` waits for the hung worker on exit — so
# each throttled call ran until JobSpy's own retries gave up.
# After LINKEDIN_BREAKER consecutive LinkedIn failures, LinkedIn is skipped for
# the rest of the run (query passes AND the COMPANY_WATCH loop). Indeed, Google,
# Dice, ATS boards and Workday are unaffected. Any success resets the count.
LINKEDIN_BREAKER = 3
_LI_STRIKES = 0
_LI_BREAKER_TRIPPED = False

def _li_result(ok):
    global _LI_STRIKES, _LI_BREAKER_TRIPPED
    if ok:
        _LI_STRIKES = 0; return
    _LI_STRIKES += 1
    if _LI_STRIKES >= LINKEDIN_BREAKER and not _LI_BREAKER_TRIPPED:
        _LI_BREAKER_TRIPPED = True
        print(f"  ❌ LinkedIn circuit breaker TRIPPED after {_LI_STRIKES} consecutive "
              f"failures (likely 429 rate-limit) — skipping LinkedIn for the rest of this run")

# Companies on iCIMS/Taleo (no clean board) surfaced explicitly via aggregators
COMPANY_WATCH = CFG.COMPANY_WATCH

STAFFING_BLOCKLIST = [
    # Name-list misses: staffing firms that led the near-miss band as if they
    # were the end employer. Relabeled copies of one req under several agency
    # names are a recurring pattern.
    "ryan consulting group", "quantam", "aroha technologies", "addison group", "new york technology partners", "io datasphere",
    "robert half","teksystems","tek systems","apex systems","insight global",
    "cybercoders","modis","randstad","adecco","manpower","staffmark",
    "collabera","genesis10","motion recruitment","hired by matrix","judge group",
    "beacon hill","vaco","diverse lynx","pyramid consulting","stefanini",
    # Confirmed staffing/recruiting shops: one reposted an identical req across
    # 6 states the same day; another tagged its own posting "W2 Only" (staffing
    # model self-disclosed); the rest are IT staffing/recruiting firms, not end
    # employers.
    "tko","varite","gdh","zencon group","american unit","epitec",
    "atlantic group","prudent technologies","integrated resources","d3 search",
    "saransh",
    # Surfaced twice in one sweep; confirmed on its own site as a
    # staffing/recruiting firm doing contract staffing and direct-hire
    # placement, not an end employer.
    "phoenix group",
    # Two misses in two days, both leading the match list as if they were the
    # end employer (one AI rationale itself called the firm IT staffing while
    # still scoring it 78).
    "ampcus","otterbase","otter base",
    # One of the largest global IT recruitment/staffing firms — same class as
    # Robert Half and TEKsystems. The AI rationale discussed it as the end
    # employer. Repeated name-list misses are the standing argument for
    # STAFFING_LANGUAGE_RE carrying the real load.
    "harvey nash","nash squared",
    # Led a match list at 78 and the AI rationale read it as the end employer;
    # confirmed on its own site as an IT staffing/recruiting shop. A
    # dash-delimited keyword-stuffed title is itself the recruiter tell.
    "request technology",
    # IT staffing firm; reached APPLY at 80 from Dice.
    "sunrise systems",
    # IT consulting/staffing firm; hit APPLY at 89 as a 100%-onsite contract
    # role for an undisclosed client.
    "techclub",
]

# WORD-BOUNDED staffing names. STAFFING_BLOCKLIST is a plain substring test on
# the company field, which is fine for distinctive names but not for generic
# ones: "system one" is inside "Ecosystem One". Names that could collide with
# a real employer go here and must match as whole words. (One reached APPLY at
# 71: a 16-week W2 contract for an undisclosed client; its own company blurb
# called it a provider of "workforce solutions, staffing, and recruiting".)
# "kforce" lives here, not in STAFFING_BLOCKLIST: as a bare substring it
# matched "Workforce" and dropped real employers. Kforce itself is allowlisted.
STAFFING_BLOCKLIST_WORDS = ["system one", "kforce"]
_STAFFING_WORDS_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(w) for w in STAFFING_BLOCKLIST_WORDS) + r")\b", re.I)

# GENERIC STAFFING-LANGUAGE DROP.
# STAFFING_BLOCKLIST is a name list, and a name list structurally cannot catch
# (a) a firm that has never surfaced before or (b) the same req relabeled
# under a different agency. This reads the POSTING instead of the company
# name, matching only third-party-representation vocabulary that a direct
# employer has no reason to use about its own opening.
# Deliberately NOT included: bare "client"/"our clients" (every MSSP, MSP and
# consultancy says it about its service book, and so do real end employers),
# "consultant" (a real job title), "contract" alone (contract length is not the
# same claim as third-party placement), "W2 employees only" (a direct employer
# saying it does not use contractors - the staffing phrase is a bare "W2 only"),
# and "no third-party candidates", which discriminates NOTHING: direct employers
# write it to refuse agency submissions and agencies write it to refuse each
# other. Tested both ways in test_sweep_filters.py section 12.
# CONTRACT POLICY: W-2 contract and contract-to-hire roles are acceptable, so
# contract-ARRANGEMENT vocabulary (corp-to-corp/C2C, "W2 only", 1099,
# contract-to-hire, C2H) does not count as staffing evidence on its own. It
# lives in the contract rules (_contract_kind / _c2c_1099_only /
# _contract_months). What stays here is AGENCY vocabulary only: right to
# represent, "our client is seeking", a self-described staffing firm,
# direct-hire placement, "for one of its clients".
STAFFING_LANGUAGE_RE = re.compile(
    r"(right\s+to\s+represent"
    r"|our\s+client\s+(?:is\s+(?:seeking|looking|hiring)|has\s+an?\s+(?:opening|opportunity))"
    r"|(?:is|are|we're|we\s+are)\s+an?\s+(?:leading\s+)?(?:it\s+)?"
    r"(?:staffing|recruiting|recruitment|executive\s+search)\s+(?:agency|firm|company)"
    r"|\b(?:staffing|recruiting)\s+and\s+(?:recruiting|staffing)\s+(?:agency|firm)\b"
    r"|direct[-\s]hire\s+placement"
    # One poster described itself as hiring "for one of its clients". Bare
    # "our client(s)" stays a deliberate non-trigger; the "one of its/their"
    # possessive is agency-shaped and narrow enough to add on its own.
    r"|\bfor\s+one\s+of\s+(?:its|their|our)\s+clients?\b)",
    re.I)

# Guard: a genuine employer occasionally quotes this vocabulary to REFUSE it
# ("no corp-to-corp"), and a security vendor may describe placing engineers
# with clients as a SERVICE. Require the phrase not to be immediately negated.
_STAFF_LANG_NEG_RE = re.compile(
    r"(no|not|without|never)\s+(?:\w+\s+){0,3}$", re.I)

def _staffing_language(job):
    """True when the POSTING TEXT self-discloses third-party placement."""
    # employment_type WAS CAPTURED AND NEVER READ. The Dice scraper stored it,
    # but nothing in either module ever looked at it, so a C2C signal sitting
    # in that field, not in the prose, was invisible. Another instance of the
    # standing lesson: the source often already answers the question before
    # you add a heuristic.
    body = (f"{job.get('title','')} {job.get('employment_type','')} "
            f"{job.get('_full') or job.get('summary','')}")
    for m in STAFFING_LANGUAGE_RE.finditer(body):
        if _STAFF_LANG_NEG_RE.search(body[max(0, m.start()-40):m.start()]):
            continue          # "no corp-to-corp", "not a staffing firm"
        return True
    return False


# STAFFING ALLOWLIST. Staffing firms still DROP BY DEFAULT: STAFFING_BLOCKLIST,
# the word list and STAFFING_LANGUAGE_RE keep their role. A row from one of
# these firms
# skips ONLY those three staffing drops and still faces every other rule
# (clearance, defense, govt, location, salary, shift, the contract rules).
# Several are also on STAFFING_BLOCKLIST deliberately - the allowlist is
# checked first, the blocklist entry stays.
# WHOLE WORDS ONLY, never a bare substring: "kforce" sits inside "Workforce",
# "robert half" inside "Robert Halford", "aquent" inside "Aquentium".
# Domains are matched against the URL HOST, or a bare domain in the company
# field - never a domain that merely appears in a query string.
STAFFING_ALLOWLIST = CFG.STAFFING_ALLOWLIST
# Tooling the candidate cannot defend in an interview; named to the AI scorer.
TOOLING_GAPS = list(getattr(CFG, "TOOLING_GAPS", []))
STAFFING_ALLOWLIST_DOMAINS = CFG.STAFFING_ALLOWLIST_DOMAINS
_STAFFING_ALLOW_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(re.escape(n).replace("\\ ", " ").replace(" ", r"\s+")
               for n in STAFFING_ALLOWLIST)
    + r")(?![a-z0-9])", re.I)
_URL_HOST_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://([^/?#:]+)", re.I)

def _staffing_allowlisted(job):
    """Matched allowlist name or domain, else None."""
    co = str(job.get("company", "") or "")
    m = _STAFFING_ALLOW_RE.search(co)
    if m:
        return re.sub(r"\s+", " ", m.group(0).lower())
    for field in (job.get("url", ""), job.get("apply_url", "")):
        hm = _URL_HOST_RE.match(str(field or "").strip())
        if not hm:
            continue
        host = hm.group(1).lower()
        for d in STAFFING_ALLOWLIST_DOMAINS:
            if host == d or host.endswith("." + d):
                return d
    for d in STAFFING_ALLOWLIST_DOMAINS:
        if re.search(r"(?<![a-z0-9.\-])" + re.escape(d) + r"(?![a-z0-9\-])", co, re.I):
            return d
    return None

# CONTRACT RULES. Policy: W-2 contract and contract-to-hire are
# acceptable. Corp-to-corp-only and 1099-only are not. Contract pay floor
# $50/hr on the TOP of the band (unlisted stays neutral). Plain contracts need
# 6+ months stated; contract-to-hire passes at any length; a plain contract
# with no stated length is KEPT with a warning.
CONTRACT_MIN_HOURLY = CFG.CONTRACT_MIN_HOURLY
CONTRACT_MIN_MONTHS = CFG.CONTRACT_MIN_MONTHS

_CONTRACT_C2H_RE = re.compile(
    r"contract[-\s]*to[-\s]*(?:hire|perm(?:anent)?)\b|\bc2h\b"
    r"|\btemp(?:orary)?[-\s]*to[-\s]*(?:hire|perm(?:anent)?)\b", re.I)
_CONTRACT_SIGNAL_RE = re.compile(
    r"\bw-?2\s+(?:only\s+)?contract"
    r"|\bw-?2\s*(?:only|candidates)\b"
    r"|\bcontract\s+(?:role|position|assignment|opportunity|engagement|job|basis|term|length|duration)\b"
    r"|\bon\s+a\s+contract\b|\(\s*contract(?:or)?\s*\)"
    r"|corp\s*[-\u2013]?\s*(?:to|2)\s*[-\u2013]?\s*corp|\bc2c\b"
    r"|\b1099\s*(?:only|candidates|contractors?|basis|position|role)\b"
    r"|\b(?:\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s*\+?\s*[-\s]?\s*(?:months?|mos?|weeks?|wks?)\s+(?:w-?2\s+)?contract\b", re.I)
_CONTRACT_TITLE_RE = re.compile(
    r"(?:^|[-\u2013(|,/]\s*)contract(?:or)?\s*(?:[)|,/\-\u2013]|$)", re.I)
_C2C_TERM = r"(?:c2c|corp\s*[-\u2013]?\s*(?:to|2)\s*[-\u2013]?\s*corp|1099)"
_C2C_ONLY_RE = re.compile(
    r"\b" + _C2C_TERM + r"(?:\s*(?:/|or|and|,)\s*" + _C2C_TERM + r")*"
    r"\s*(?:candidates\s+|contractors?\s+|consultants\s+|basis\s+)?only\b"
    r"|\bonly\s+(?:on\s+(?:a\s+)?)?" + _C2C_TERM + r"\b"
    r"|\bno\s+w-?2\b", re.I)
_W2_OFFERED_BEFORE_RE = re.compile(r"\bw-?2\s*(?:/|or|and|,)\s*$", re.I)

def _contract_body(job):
    return (f"{job.get('title','')} {job.get('employment_type','')} "
            f"{job.get('_full') or job.get('summary','')}")

def _unnegated(rx, body):
    """True when rx matches somewhere NOT immediately negated ("no C2C")."""
    for m in rx.finditer(body):
        if _STAFF_LANG_NEG_RE.search(body[max(0, m.start()-40):m.start()]):
            continue
        return True
    return False

def _contract_kind(job):
    """'c2h' | 'contract' | None. A TAG, never a drop by itself."""
    et = re.sub(r"[^a-z0-9]+", " ", str(job.get("employment_type") or "").lower())
    body = _contract_body(job)
    if ("contract to hire" in et or "contract to perm" in et
            or _unnegated(_CONTRACT_C2H_RE, body)):
        return "c2h"
    if (re.search(r"\b(?:contract|c2c|1099)\b", et)
            or _CONTRACT_TITLE_RE.search(str(job.get("title", "") or ""))
            or _unnegated(_CONTRACT_SIGNAL_RE, body)):
        return "contract"
    return None

def _c2c_1099_only(job):
    """True when the posting restricts itself to corp-to-corp and/or 1099.
    "W2 or C2C" passes; "C2C only", "1099 only", "corp-to-corp only",
    "only C2C", "no W2" drop. A negated phrase ("no C2C only W2") and a C2C
    term that directly follows an offered W2 ("W2 or C2C only") do not."""
    body = _contract_body(job)
    for m in _C2C_ONLY_RE.finditer(body):
        pre = body[max(0, m.start()-40):m.start()]
        if m.group(0).lower().startswith("no"):
            return True
        if _STAFF_LANG_NEG_RE.search(pre) or _W2_OFFERED_BEFORE_RE.search(pre):
            continue
        return True
    return False

_NUMWORD = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
            "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12}
_LEN_N = r"(\d{1,2}(?:\.\d)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_CONTRACT_LEN_RE = re.compile(
    r"\b" + _LEN_N + r"\s*\+?\s*(?:(?:-|\u2013|to)\s*" + _LEN_N + r"\s*\+?\s*)?[-\s]?\s*"
    r"(months?|mos?|weeks?|wks?|years?|yrs?)(?![a-z])", re.I)
_CONTRACT_LEN_CUE_RE = re.compile(
    r"contract|duration|assignment|engagement|\bterm\b|length|c2h|extension|project", re.I)

def _len_num(s):
    if s is None:
        return None
    s = s.lower()
    if s in _NUMWORD:
        return float(_NUMWORD[s])
    try:
        return float(s)
    except ValueError:
        return None

def _contract_months(job):
    """Stated contract length in months, or None when not stated.
    FIRST cued mention wins (the base term, not a later "possible extension");
    a range takes its UPPER bound ("3-6 months" = up to 6, kept). Mentions
    followed by "of"/"in"/"experience" are tenure, not term, and skipped."""
    body = _contract_body(job)
    for m in _CONTRACT_LEN_RE.finditer(body):
        tail = body[m.end():m.end() + 40].lower()
        if "experience" in tail or re.match(r"\s*(?:of|in)\b", tail):
            continue
        if not _CONTRACT_LEN_CUE_RE.search(body[max(0, m.start()-60):m.end() + 60]):
            continue
        lo = _len_num(m.group(1))
        hi = _len_num(m.group(2)) if m.group(2) else lo
        if hi is None:
            continue
        unit = m.group(3).lower()
        if unit.startswith("w"):
            return round(hi / 4.33, 1)
        if unit.startswith("y"):
            return hi * 12
        return hi
    return None

def _contract_display_lines(job):
    """Console lines for contract / allowlisted rows. Used by every printer
    (verdict, match list, near-miss list) so the label cannot go unseen."""
    out = []
    ck = job.get("_contract")
    if ck == "c2h":
        out.append("\U0001f9fe CONTRACT \u2014 contract-to-hire; confirm W-2 and conversion terms")
    elif ck == "contract":
        cm = job.get("_contract_months")
        out.append("\U0001f9fe CONTRACT" + (f" \u2014 ~{cm:.0f}-month term stated" if cm is not None else ""))
        if job.get("_contract_len_unstated"):
            out.append("\u26a0\ufe0f contract length not stated")
    if job.get("_staffing_allowlisted"):
        out.append(f"\U0001f3f7 via allowlisted staffing firm ({job['_staffing_allowlisted']}) "
                   "\u2014 end client may be undisclosed")
    return out

# Company-level defense/intelligence-contractor block, same
# pattern as STAFFING_BLOCKLIST (checked against company field, hard-blocks
# in passes_preflight). The existing NEGATIVES list only catches this in
# kw_score as a soft -30, and only if the contractor's name happens to
# appear in a thin title+summary that never got JD-enriched. Sev1Tech (DHS/
# Army/Space Force contractor, confirmed via company site) slipped
# through both those a Denver-titled "Cyber Security Analyst"/"Cyber Analyst"
# pair. Add confirmed contractors here as they surface — this is for
# companies whose *entire business* is government/defense contracting, not
# companies that merely have one federal-facing team (see the Spire
# title-guard below instead for that narrower case).
DEFENSE_CONTRACTOR_BLOCKLIST = [
    # CONNECTED LOGISTICS. Top-scoring row of an entire run
    # ("Risk and Compliance Analyst", Springfield VA, 95/100 REVIEW) and a
    # federal contractor: ClearanceJobs hosts its employer profile for
    # security-cleared defense/intelligence roles, its own live reqs read
    # "Contingent Upon Contract Award" for government network engineering, and
    # its reviews describe Defense Logistics Agency client work. Hit no
    # existing guard — the title is clean, the JD never said "clearance", and
    # the name reads commercial.
    "connected logistics",
    "sev1tech","sev1 tech","koniag","tuknik","voyager technologies",
    "leidos","booz allen","saic","mantech","lockheed","raytheon",
    "northrop","general dynamics","l3harris","caci","peraton","parsons",
    # Confirmed via company-site research during a full
    # manual pass of one sweep batch: Saronic (Navy USV production
    # contracts, DoD Replicator initiative), Persistent Systems (Clearfield UT
    # req explicitly "supporting a DoD program of record"), ARGO Cyber Systems
    # (SDVOSB, DHS/intelligence-community MSSP, Top Secret clearance shop).
    "saronic","persistent systems","argo cyber",
    # Constellation West "Cybersecurity Analyst-MID" (Colorado
    # Springs) scored 72 and led the match list with an AI rationale reading
    # "no public-sector/federal/clearance flags detected." It is a prime
    # federal contractor supporting USASMDC (Army Space and Missile Defense
    # Command): on-site Colorado Springs, ACTIVE SECRET clearance, DoD 8140
    # cert, RMF/FISMA/eMASS/STIGs. Note WHY nothing caught it - LinkedIn
    # stripped the "with Security Clearance" suffix that ClearanceJobs,
    # Haystack and Dice all carry in the title, so the title-level clearance
    # signal was destroyed by the source, not by our regex.
    "constellation west",
]

# Hard block, not just a scoring penalty. This is a critical rule
# (all government/public-sector excluded), and a soft -30 in kw_score wasn't
# enough to stop a "GRC Analyst – Public Sector" posting from scoring 81/100
# and nearly appearing as a top match. Checked against title+summary text.
# Government employers by NAME SHAPE, not one literal at a time.
# NEGATION IS LOAD-BEARING: "City of Hope" is a private nonprofit cancer centre
# and a legitimate healthcare employer for the user - it must not drop.
GOVT_EMPLOYER_RE = re.compile(
    r"^(?:the\s+)?(?:state|commonwealth|city|county|town|township|village|"
    r"borough|parish)\s+of\s+|\bdepartment\s+of\s+(?!labor\s+relations\b)", re.I)
_GOVT_EMPLOYER_NEG_RE = re.compile(r"city\s+of\s+hope", re.I)

def _govt_employer_name(job):
    co = str(job.get("company", "") or "")
    if _GOVT_EMPLOYER_NEG_RE.search(co):
        return False
    return bool(GOVT_EMPLOYER_RE.search(co))

# SPLIT for the Colorado-government allowance. Public-sector
# terms are skipped for Colorado public employers; FEDERAL terms always drop.
# "state of colorado" and "city of denver" were REMOVED outright: Colorado
# government is now allowed, and a private posting that merely mentions the
# State of Colorado (residency, licensing) was being dropped by this text scan.
GOVT_PUBLIC_SECTOR_TERMS = [
    "public sector","municipal government","county government","civil service",
]
GOVT_FEDERAL_TERMS = [
    "federal agency","department of defense",
    # The list had "department of defense" but no military branches or
    # intelligence/federal agencies by name. "Security Specialist — U.S. Army
    # Intelligence and Security Command (Joint Base Pearl Harbor-Hickam)" surfaced in
    # one sweep and cleared every existing government guard.
    "u.s. army","us army","united states army","u.s. navy","us navy",
    "u.s. air force","us air force","marine corps","space force",
    "national guard","coast guard","intelligence and security command",
    "defense intelligence agency","national security agency",
    "central intelligence agency","federal bureau of investigation",
    "department of homeland security","veterans affairs","federal government",
    "excepted service","joint base",
]
GOVT_BLOCKLIST = GOVT_PUBLIC_SECTOR_TERMS + GOVT_FEDERAL_TERMS

# Company-level government/public-sector block, same pattern as
# DEFENSE_CONTRACTOR_BLOCKLIST (checked against company field, hard-blocks in
# passes_preflight). GOVT_BLOCKLIST above only checks title+summary text, so a
# government employer whose posting never says "public sector" slips through.
# Seeded with Denver-local quasi-governmental entities that surface constantly
# in Denver-area searches: Denver Health (Denver Health and Hospital Authority,
# a political subdivision) and Pinnacol Assurance (state workers'-comp entity).
GOVT_COMPANY_BLOCKLIST = [
    "denver health","pinnacol",
]

# Public universities were never treated as public-sector even
# though the standing exclusion names them explicitly; West Virginia University
# scored 53 and sat in the near-miss list. Deliberately NOT a generic
# "university of ..." match, because that would wrongly drop private schools
# (University of Denver, University of Chicago, University of Southern
# California). Two-part test: structural markers that are reliably public in
# the US, plus a curated list of public flagships/systems.
PUBLIC_UNIVERSITY_RE = re.compile(
    r"\b(state\s+(university|college)|community\s+college|technical\s+college"
    r"|university\s+system|board\s+of\s+regents|land[\s-]grant|public\s+university"
    r"|school\s+district|unified\s+school|county\s+schools?|public\s+schools?)\b", re.I)
PUBLIC_UNIVERSITY_NAMES = [
    # Colorado
    "university of colorado","cu boulder","cu denver","cu anschutz","cu system",
    "colorado school of mines","university of northern colorado",
    "western colorado university","fort lewis college","auraria",
    # national publics that surface in remote searches
    "west virginia university","university of michigan","university of texas",
    "university of florida","university of washington","university of virginia",
    "virginia tech","virginia commonwealth","george mason","james madison university",
    "rutgers","purdue","indiana university","university of maryland",
    "university of minnesota","university of wisconsin","university of illinois",
    "university of arizona","university of utah","university of oregon",
    "university of nebraska","university of kansas","university of missouri",
    "university of kentucky","university of tennessee","university of alabama",
    "university of georgia","georgia institute of technology","georgia tech",
    "university of south carolina","university of north carolina","unc chapel hill",
    "texas a&m","university of houston","university of central florida",
    "university of oklahoma","university of arkansas","louisiana state university",
    "university of nevada","unlv","university of idaho","university of montana",
    "university of wyoming","university of new mexico","university of hawaii",
    "university of alaska","university of maine","university of vermont",
    "university of new hampshire","university of connecticut","uconn",
    "university of rhode island","university of massachusetts","umass",
    "university of delaware","university of iowa","university of north dakota",
    "university of south dakota","university of memphis","university of pittsburgh",
    "penn state","temple university","wayne state","suny","cuny","cal poly",
    "university of california","uc berkeley","uc davis","uc irvine","uc san diego",
]

def _is_public_education(job):
    co = (job.get("company","") or "").lower()
    if not co: return False
    if PUBLIC_UNIVERSITY_RE.search(co): return True
    return any(n in co for n in PUBLIC_UNIVERSITY_NAMES)

# POLICY: COLORADO public employers are
# ALLOWED - State of Colorado agencies, Colorado counties/cities/towns and
# special districts, Colorado public schools (K-12 districts, public colleges
# and universities) and any other Colorado government entity (Denver Health,
# Pinnacol, RTD, Denver Water, DIA...). FEDERAL government is still a hard drop,
# including federal agencies/labs physically in Colorado (VA, NREL, NIST/NOAA
# Boulder, USGS, Denver Federal Center, military installations). Government of
# any OTHER state or locality still drops.
# Requires POSITIVE Colorado evidence: Colorado in the employer name, a known
# Colorado entity, or a government-shaped name ("City of Aurora") whose posting
# location is in Colorado. A bare "Department of ..." qualifies ONLY with
# Colorado in the name, because federal departments keep Denver offices.
# The clearance / background-investigation rule is UNCHANGED for these rows.
COLORADO_GOVT_NAMES = CFG.COLORADO_GOVT_NAMES
_CO_GOVT_NAME_RE = re.compile(
    r"\bstate\s+of\s+colorado\b"
    r"|\bcolorado\s+(?:department|dept\.?|office|division|bureau|commission|board)\s+(?:of|for)\b"
    r"|\bcolorado\s+(?:judicial\s+(?:branch|department)|state\s+patrol|general\s+assembly"
    r"|legislative\s+council|governor'?s\s+office)\b"
    r"|\b(?:cdot|cdphe|cdhs|cdle|hcpf)\b", re.I)
_CO_LOCAL_SHAPE_RE = re.compile(
    r"^(?:the\s+)?(?:city|county|town|village|city\s+(?:and|&)\s+county)\s+of\s+"
    r"|^[a-z .'-]+\s+county(?:\s+(?:government|public\s+health|human\s+services|colorado))?"
    r"\s*(?:,\s*(?:colorado|co))?\s*$"
    r"|\b(?:fire\s+protection|water\s+(?:and|&)\s+sanitation|sanitation|metropolitan"
    r"|park\s+(?:and|&)\s+recreation|library)\s+district\b", re.I)
_CO_K12_RE = re.compile(
    r"\b(?:public\s+schools?|school\s+district|academy\s+district|boces)\b", re.I)
# Federal veto. "Federal Heights" is a Colorado city - carved out. Colorado has
# its own Departments of Agriculture/Transportation/Labor, so only federal-only
# departments are named here; other federal departments are kept out because a
# bare "Department of ..." never qualifies without Colorado in the name.
_FEDERAL_EMPLOYER_RE = re.compile(
    r"\b(?:u\.?\s?s\.?|united\s+states)\s+(?:department|dept|army|navy|air\s+force|space\s+force"
    r"|marine|coast\s+guard|geological|forest|fish|bureau|mint|census|marshals?|attorney"
    r"|postal|government|agency)"
    r"|\bfederal\b(?!\s+heights)|\bveterans\s+affairs\b|\bnational\s+guard\b"
    r"|\b(?:nrel|noaa|nist|usgs|gsa|epa|fema|faa|usps)\b"
    r"|\bnational\s+(?:renewable\s+energy|oceanic|institute\s+of\s+standards|park\s+service|laboratory)"
    r"|\b(?:air|space)\s+force\b|\barmy\b|\bnavy\b|\bmarine\s+corps\b"
    r"|\bdepartment\s+of\s+(?:defense|energy|the\s+interior|interior|homeland|veterans)", re.I)
_CO_LOC_RE = re.compile(r"\bCO\b|(?i:\bcolorado\b)")

def _colorado_govt(job):
    """True when the employer is a Colorado state/local/public-education body
    (allowed by policy). Never True for a federal employer."""
    co = str(job.get("company", "") or "")
    if not co.strip():
        return False
    if _FEDERAL_EMPLOYER_RE.search(co):
        return False
    col = co.lower()
    if any(n in col for n in COLORADO_GOVT_NAMES):
        return True
    if _CO_GOVT_NAME_RE.search(co):
        return True
    loc = str(job.get("location", "") or "")
    co_evidence = ("colorado" in col or bool(_CO_LOC_RE.search(loc))
                   or _is_denver_metro(loc))
    if not co_evidence or _GOVT_EMPLOYER_NEG_RE.search(co):
        return False
    return bool(_CO_LOCAL_SHAPE_RE.search(co) or _CO_K12_RE.search(co)
                or PUBLIC_UNIVERSITY_RE.search(co))

# AI-training / data-labeling gig platforms that post domain-titled "analyst/expert"
# listings (e.g. "Cloud Security Analyst") that are freelance gig work, not employment.
GIG_BLOCKLIST = [
    "alignerr","outlier","dataannotation","data annotation","remotasks","mercor",
    "scale ai","scaleai","surge ai","surgehq","appen","prolific","toloka",
    "clickworker","oneforma","welocalize","invisible technologies",
    "crossing hurdles","crossinghurdles",
]

# Ghost / resume-harvester shell companies: unknown outfits posting
# duplicate generic "Compliance Analyst" / "IT Security Analyst" listings with NO
# location, typical of LinkedIn resume-scraping or fake pipelines. Confirmed pattern
# in one near-miss batch (CodeVertex ×2, Cyber Focus AI — all location-blank
# dupes). Company-name match; add new offenders here as they surface.
SPAM_BLOCKLIST = [
    "codevertex","code vertex","cyber focus ai","cyberfocus ai","cyber focus",
    # More ghost/harvester reposters — no-location generic
    # listings and geographically-nonsensical orgs (a Bangladesh Rotaract club
    # posting a NYC analyst role; a Knoxville council posting a Minneapolis role).
    "careerscape","rotaract","knoxville technology council",
    # Job-board aggregators posting as if they were the employer.
    # TalentAlly ("Information Assurance Analyst", 72) and Jobs Ai ("Information
    # Security Specialist", 53) both surfaced with no real company behind them,
    # so there is nothing to verify or apply to.
    "talentally","talent ally","jobs ai","jobsai","virtualvocations","virtual vocations",
    "jobleads","lensa","ziprecruiter posting","dice sourcing","get it recruit",
    # HAYSTACK. "Cyber Security Specialist — Haystack" reached 69
    # in one run with a blank location and no salary. Haystack is a
    # cybersecurity JOB BOARD, not an employer — this file already names it as
    # one, in the Constellation West note above (LinkedIn strips the "with
    # Security Clearance" suffix that "ClearanceJobs, Haystack and Dice all
    # carry"). A board posting as the company leaves nothing to verify and
    # nothing to apply to, which is the exact TalentAlly/Jobs Ai pattern this
    # list already covers.
    "haystack",
    # JOBGETHER. "Cyber Threat Analyst" reached 72 with a blank
    # location and a structured is_remote flag. Jobgether describes itself as
    # "the largest remote job platform, with over 200,000 remote jobs" — it
    # RE-POSTS other employers' reqs under its own name, so the company field
    # names the platform and the real employer is nowhere in the row. Identical
    # to the Haystack / TalentAlly / Jobs Ai pattern: nothing to verify, and no
    # way to check clearance, work model or state eligibility against an
    # employer you cannot identify.
    "jobgether",
    # LADDERS and CONFIDENTIAL. Both reached one run's APPLY/REVIEW
    # list ("InfoSec Analyst — Ladders, $121,000", 80/100 APPLY; "Information
    # Security Officer — Confidential Jobs", 95/100 REVIEW) and BOTH were dead
    # on arrival — neither was accepting applications. Ladders
    # is theladders.com, a $100K+ job BOARD that re-lists other employers' reqs
    # under its own name; "Confidential" is an anonymised posting with no
    # employer at all. Same failure as Jobgether/Haystack/TalentAlly: the
    # company field names the intermediary, so clearance, work model and state
    # eligibility cannot be checked against anyone. Matched exactly, not by
    # substring — "ladders" would swallow a real ladder manufacturer and
    # "confidential" appears in ordinary JD boilerplate.
    # WIRAA. "Cyber Security Analyst - Remote" reached 83/APPLY; the
    # JD body was a Lead IAM Engineer req in Atlanta asking 8-10 yrs. Wiraa is a
    # job aggregator re-posting other employers' reqs under its own name and a
    # relabeled title — the same no-verifiable-employer pattern as Jobgether.
    "wiraa",
]

# EXACT-MATCH spam names. SPAM_BLOCKLIST is a substring test,
# which is right for distinctive names ("jobgether") and wrong for short
# generic ones. These are compared against the fully normalized company only.
SPAM_EXACT = {
    "ladders", "theladders", "the ladders", "ladderscom",
    "confidential", "confidential jobs", "confidential job",
    "confidential company", "confidential employer", "undisclosed",
    "undisclosed company", "company confidential",
}

# Soft ghost-poster heuristic, NOT a blocklist. SPAM_BLOCKLIST
# above is for company names already confirmed bad; this instead flags ANY
# new company matching the same signature (LinkedIn source + blank location
# + blank salary + a description too short to be real) so a fresh crop of
# harvester reposts (Cyberr, AARATECH, Aroghia Group, iConsultera, HRize,
# Med A/Rx, Morph Enterprise, Mesh, Axis Technologies — all hit this exact
# pattern in one sweep) gets flagged for a legitimacy check instead of
# silently read as a real opportunity. Deliberately never filters — a real
# small employer could look identical from the outside, so this is a prompt
# to verify, not a verdict.
def _ghost_risk(job):
    if job.get("source","") != "Linkedin": return False
    loc = (job.get("location") or "").strip()
    sal = str(job.get("salary") or "").strip().lower()
    summ = job.get("summary","") or ""
    return (not loc) and (sal in ("", "nan")) and len(summ) < 100

TARGET_TITLES = CFG.TARGET_TITLES
TIER1 = CFG.TIER1
TIER2 = CFG.TIER2
# Standing sector priority on healthcare and finance. This is a
# keyword-level bonus so a sector-priority role can't be cut before it ever
# reaches AI scoring (kw_score has a 35-point floor to advance); the AI
# scorer separately gets an explicit company-quality bonus for the same two
# sectors, so the preference applies at both stages, not just one.
SECTOR_PRIORITY = CFG.SECTOR_PRIORITY
NEGATIVES = CFG.NEGATIVES
CANDIDATE = CFG.CANDIDATE

def load_seen():
    if SEEN_JOBS_FILE.exists():
        try: return set(json.loads(SEEN_JOBS_FILE.read_text()))
        except: return set()
    return set()

def save_seen(seen):
    SEEN_JOBS_FILE.write_text(json.dumps(list(seen)))

def make_id(title, company, url=""):
    return hashlib.md5(f"{title.lower().strip()}{company.lower().strip()}{url}".encode()).hexdigest()

# Titles above the analyst band (Senior/Lead/Manager/etc.) or non-analyst IC
# tracks (Engineer) — dropped before scoring. "Analyst II" stays (mid, not senior).
TITLE_EXCLUDE_RE = re.compile(
    r"\b(senior|sr|staff|principal|lead|manager|director|head|vp|vice\s+president|chief|architect|developer)\b",
    re.I)

# "engineer" was a blanket exclude, but the startup ATS boards
# title analyst-band work "Engineer" (GRC Engineer, Security Engineer I,
# Vulnerability Management Engineer — cf. the live Aquent role). Engineer
# titles are now allowed only when they carry an analyst-band signal; a bare
# "Security Engineer" (dev-heavy IC track) still drops in passes_preflight.
ENGINEER_ALLOW_RE = re.compile(
    r"(vulnerability|grc|compliance|governance|risk|detection|associate|junior|jr\.?|entry|\b(i|ii|1|2)\b)",
    re.I)

# Off-lane ops / infrastructure / DR roles that sometimes wear a "risk analyst" title
# (title-scoped so GRC roles that merely mention DR in the description are unaffected).
# Added legal/business "conflicts review/analyst" (regulatory conflict-of-
# interest work, not InfoSec — cf. Transamerica false positive) and standalone
# "enterprise risk" analyst (broad ERM, not security/IT risk — cf. True Anomaly).
# "IT enterprise risk" / "enterprise security risk" still pass since the security
# qualifier precedes and the bare "enterprise risk" bigram won't match those.
# Physical security / asset protection. The "security specialist" and
# "security officer" queries repeatedly surface retail loss-prevention, guard, and
# executive-protection roles (Target x5, Denver Center for the Performing Arts, SpaceX
# Physical Security Specialist, Army INSCOM). None are InfoSec.
TITLE_PHYSICAL_SEC_RE = re.compile(
    r"\b(asset\s+protection|loss\s+prevention|physical\s+security|executive\s+protection"
    r"|security\s+(guard|officer\s+(i|ii|1|2)?\b)|security\s+patrol|armed\s+security"
    r"|unarmed\s+security|surveillance\s+operator|gate\s+guard|access\s+control\s+officer"
    r"|corporate\s+security\s+officer|store\s+security|site\s+security"
    # "Corporate Security Specialist" (Tower Hill Insurance,
    # Lexington KY) reached 51 and burned an AI call whose own rationale said
    # the title "does not clearly map to candidate's six target analyst roles."
    # In corporate-security org charts the SPECIALIST/COORDINATOR band is the
    # physical/executive-protection tier — the ANALYST band is the one that is
    # sometimes InfoSec, so it is deliberately left out of this alternation.
    r"|corporate\s+security\s+(specialist|coordinator|supervisor))\b",
    re.I)

TITLE_OFFLANE_RE = re.compile(
    r"\b(data\s*center|disaster\s+recovery|rack[\s-]?and[\s-]?stack|structured\s+cabling|cabling|dcim"
    r"|conflicts?\s+(review|analyst|clearance)|enterprise\s+risk\s+analyst"
    r"|retirement\s+plan|plan\s+compliance|benefits\s+compliance|erisa)\b",
    re.I)

# Spire Global's "GRC Analyst, Federal & Customer Programs" role
# (confirmed: requires active US security clearance or eligibility,
# CMMC certs, export-controlled tech access, 3-days-onsite hybrid — genuinely
# defense-adjacent despite Spire not being a pure defense contractor) keeps
# reposting under new listing IDs and resurfacing as a fresh "STRONG" match.
# Company-wide block would be too broad (Spire also has ordinary commercial
# roles), so this is scoped to the specific title suffix instead.
SPIRE_FEDERAL_RE = re.compile(r"federal\s*&?\s*customer\s+programs", re.I)

# ══════════════════════════════════════════════════════════════════════
# Three sweeps in a row produced top-scoring "matches" that
# had to be disqualified by hand. Root causes fixed below.
# ══════════════════════════════════════════════════════════════════════

# (1) NON-US LOCATIONS. FIS "Cybersecurity Analyst I" scored 72 at facility
# code "BRA SAOP 215" (Sao Paulo, Brazil); Mastercard Bogota scored 69;
# Airwallex Shanghai 52. Only Canada was ever excluded. Workday encodes the
# country as a 3-letter ISO prefix in the facility code, which nothing parsed.
# Airport-code collisions (IND=Indianapolis, PHL=Philadelphia, COL=Columbus)
# are deliberately left OUT of the ISO set and caught by name instead.
NON_US_ISO3 = {
    "BRA","MEX","CHN","POL","ROU","CRI","ARG","CHL","PER","GBR","IRL","DEU",
    "FRA","ESP","ITA","NLD","BEL","SWE","NOR","DNK","FIN","CHE","AUT","PRT",
    "GRC","TUR","ISR","ARE","ZAF","EGY","NGA","KEN","JPN","KOR","SGP","MYS",
    "IDN","THA","VNM","HKG","TWN","AUS","NZL","CAN","LTU","LVA","EST","CZE",
    "HUN","BGR","HRV","SRB","UKR","PAK","BGD","LKA","RUS","SVK","SVN","DOM",
    "GTM","PAN","URY","ECU","BOL","PRY","VEN",
    # FIS "Cybersecurity Analyst II" at facility code
    # "PHL MANI 2305" (FIS's MANILA, PHILIPPINES site) led the match list at
    # 75/100. The ISO3 facility-prefix mechanism was already here and already
    # tested ("BRA SAOP 215"); the set simply had no PHL. Audited the whole set
    # against the offshore/nearshore hubs that appear in these feeds and
    # backfilled every gap. NOTE: US territories (PRI, GUM, VIR, ASM, MNP) are
    # deliberately NOT here - those are US locations.
    "PHL","IND","COL","LKA","NPL","KHM","MMR","LAO","MNG","BRN",
    "SAU","JOR","LBN","KWT","BHR","OMN","MAR","TUN","DZA","GHA","TZA","UGA",
    "RWA","ETH","SEN","CIV","CMR","ZWE","ZMB","MUS",
    "ARM","GEO","AZE","KAZ","UZB","KGZ","BLR","MDA","ALB","MKD","BIH","MNE",
    "CYP","MLT","LUX","ISL","MCO","AND","GIB","JEY","IMN",
    "HND","SLV","NIC","BLZ","JAM","TTO","BRB","BHS","HTI","GUY","SUR","CUB",
    "FJI","PNG","NCL","PYF",
}

# AIRPORT-CODE COLLISION GUARD. Two entries above double as IATA
# codes for US cities: PHL (Philadelphia) and IND (Indianapolis). The US-state
# guard in _is_non_us_location() catches the normal forms ("PHL, PA",
# "Indianapolis, IN") before the ISO3 check is ever reached, but a bare "PHL"
# with no state would be ambiguous. For these codes ONLY, require the Workday
# facility shape - ISO3 followed by another uppercase/numeric token, e.g.
# "PHL MANI 2305" - before treating the prefix as a country code.
AMBIGUOUS_ISO3 = {"PHL","IND"}
WD_FACILITY_RE = re.compile(r"^\s*[A-Z]{3}\s+[A-Z0-9]")
# Full names + unambiguous foreign metros. US homonyms (Paris TX, Athens GA,
# Warsaw IN, Madrid IA, Lima OH, Peru IN, Prague OK) are safe because the
# US-state guard runs first and short-circuits before this regex is reached.
NON_US_NAME_RE = re.compile(
    r"\b(brazil|brasil|sao\s*paulo|s[a\u00e3]o\s*paulo|mexico|guadalajara|monterrey"
    r"|colombia|bogot[a\u00e1]|medell[i\u00ed]n|argentina|buenos\s+aires|chile|santiago"
    r"|peru|lima\s+peru|uruguay|montevideo|costa\s+rica|san\s+jos[e\u00e9]\s+costa"
    r"|guatemala|panama|dominican\s+republic|ecuador|bolivia|paraguay|venezuela"
    r"|india|bangalore|bengaluru|hyderabad|chennai|pune|gurgaon|gurugram|noida"
    r"|mumbai|new\s+delhi|kolkata|ahmedabad|philippines|manila|cebu|makati|taguig"
    r"|china|shanghai|beijing|shenzhen|guangzhou|hong\s+kong|taiwan|taipei"
    r"|singapore|malaysia|kuala\s+lumpur|indonesia|jakarta|thailand|bangkok"
    r"|vietnam|viet\s+nam|hanoi|ho\s+chi\s+minh|japan|tokyo|osaka|korea|seoul"
    r"|pakistan|karachi|lahore|bangladesh|dhaka|sri\s+lanka|colombo"
    r"|poland|warsaw|krak[o\u00f3]w|wroclaw|gdansk|romania|bucharest|cluj"
    r"|lithuania|vilnius|kaunas|latvia|riga|estonia|tallinn|czech|czechia|prague"
    r"|hungary|budapest|bulgaria|sofia|croatia|zagreb|serbia|belgrade|ukraine|kyiv|kiev"
    r"|slovakia|bratislava|slovenia|ljubljana|russia|moscow"
    r"|germany|berlin|munich|frankfurt|hamburg|cologne|d[u\u00fc]sseldorf|stuttgart"
    r"|france|paris\s+france|lyon|toulouse|spain|madrid\s+spain|barcelona|valencia"
    r"|italy|milan|rome\s+italy|turin|netherlands|amsterdam|rotterdam|utrecht"
    r"|belgium|brussels|antwerp|sweden|stockholm|gothenburg|norway|oslo"
    r"|denmark|copenhagen|finland|helsinki|switzerland|zurich|z[u\u00fc]rich|geneva|basel"
    r"|austria|vienna|portugal|lisbon|lisboa|porto|greece|athens\s+greece"
    r"|ireland|dublin|belfast|scotland|edinburgh|glasgow|wales|cardiff"
    r"|united\s+kingdom|england|london\s+uk|manchester\s+uk|birmingham\s+uk"
    r"|turkey|t[u\u00fc]rkiye|istanbul|ankara|israel|tel\s+aviv|jerusalem"
    r"|united\s+arab\s+emirates|dubai|abu\s+dhabi|saudi\s+arabia|riyadh|qatar|doha"
    r"|south\s+africa|johannesburg|cape\s+town|egypt|cairo|nigeria|lagos|kenya|nairobi"
    r"|morocco|casablanca|tunisia|australia|sydney|melbourne|brisbane|perth"
    r"|new\s+zealand|auckland|wellington\s+nz)\b",
    re.I)
# Uppercase-only match on the RAW string so lowercase words ("in", "or", "me",
# "hi", "ok") can't false-positive as state abbreviations.
US_STATE_RE = re.compile(
    r"\b(A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]"
    r"|OH|OK|OR|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b"
    r"|\b(alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware"
    r"|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana"
    r"|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana"
    r"|nebraska|nevada|new\s+hampshire|new\s+jersey|new\s+mexico|new\s+york"
    r"|north\s+carolina|north\s+dakota|ohio|oklahoma|oregon|pennsylvania"
    r"|rhode\s+island|south\s+carolina|south\s+dakota|tennessee|texas|utah|vermont"
    r"|virginia|washington|west\s+virginia|wisconsin|wyoming)\b", re.I)

CLEARANCE_REQ_RE = re.compile(
    r"(?:active|current|existing|maintain\w*|obtain\w*|possess\w*|eligib\w*\s+for|hold\w*)"
    r"\s+(?:and\s+\w+\s+)?(?:a\s+|an\s+)?(?:us\s+|u\.s\.\s+|dod\s+|doe\s+)?"
    r"(?:ts\s*/\s*sci|top[-\s]secret|secret|security|government|federal)"
    r"[-\s]clearance"
    r"|(?:ts\s*/\s*sci|top[-\s]secret|secret|security)[-\s]clearance\s+(?:is\s+)?"
    r"(?:required|mandatory|a\s+must)"
    r"|\bclearance[-\s]required\b|\brequires?\s+(?:a\s+)?(?:security\s+)?clearance\b"
    # CLEARANCE NARROWED (policy): only a FEDERAL security clearance excludes;
    # any other background check is acceptable.
    # REMOVED: public trust, position risk designation, SF-85/85P, Tier 1/2,
    # national agency check, favorable adjudication, suitability determination,
    # CJIS, and fingerprint-based checks. KEPT: Secret/TS/SCI and federal
    # security clearances, DOE Q/L clearances, and the clearance-level
    # investigations (Tier 3 = Secret, Tier 5 / SSBI = Top Secret).
    r"|\btier\s+[35]\s+(?:background\s+)?investigation\b"
    r"|\bsingle[-\s]scope\s+background\s+investigation\b|\bssbi\b"
    r"|(?:\bdoe\s+)?(?-i:\b[QL])[-\s]clearance\b"
    # TS/SCI names a federal clearance on its own; "Active TS/SCI with polygraph"
    # never says the word "clearance" and matched nothing before this line.
    r"|\bts\s*/\s*sci\b|\btop[-\s]secret\s*/\s*sci\b"
    r"|\bdod\s*8140\b|\bdod\s*8570\b"
    # Horizon3.ai SOC Analyst read "eligible for and successfully
    # secure a US Federal Security Clearance" and matched NOTHING. The first
    # alternative allows one filler word ("and successfully") but then demands
    # the clearance noun immediately, so the verb "secure" broke it; no other
    # branch matches a bare clearance phrase that never says "required".
    # A bare noun-phrase trigger is safe because _CLR_NEG_RE still guards the
    # denial forms ("does not require a security clearance") per match.
    r"|\b(?:us\s+|u\.s\.\s+)?(?:federal\s+|government\s+)?(?:security|government)\s+clearance\b",
    re.I)
# Negation guard, same shape as AI_DISQUALIFIER_NEGATION_RE: postings routinely
# say "no security clearance is required." Checked per MATCH rather than
# per-document, so a JD that says "no clearance required" AND "must pass a Tier
# 2 investigation" still drops on the second hit.
_CLR_NEG_RE = re.compile(
    r"\b(?:no|not|without|never|doesn'?t|does\s+not|won'?t|nor)\b[^.;]{0,60}$", re.I)

_PUBLIC_TRUST_PREFIX_RE = re.compile(r"public[-\s]+trust\W*$", re.I)

def _clearance_required(job):
    """True when the posting requires a FEDERAL SECURITY CLEARANCE (public
    trust, CJIS, fingerprint and other checks are allowed). Scans the UNTRUNCATED JD (_full)
    because this class of language lives in the back half of a long JD, past
    the 4000-char summary cap. See the Rubrik measurements in
    preflight_reason()."""
    txt = f"{job.get('title','')} {job.get('_full') or job.get('summary','')}"
    for m in CLEARANCE_REQ_RE.finditer(txt):
        if _CLR_NEG_RE.search(txt[max(0, m.start() - 70):m.start()]):
            continue
        # "Public Trust clearance required" is a public-trust
        # background check, not a federal security clearance. Allowed.
        if _PUBLIC_TRUST_PREFIX_RE.search(txt[max(0, m.start() - 30):m.start()]):
            continue
        return True
    return False

# DEFENSE-INDUSTRIAL-BASE SIGNAL, a CAP not a drop. Muon Space
# "Senior Security Risk Analyst" reached 95/REVIEW while mapping controls to
# CMMC and NIST 800-171 — DoD supply-chain compliance, i.e. the employer sells
# into DoD, which sits against the defense-contractor exclusion. CMMC and the
# DFARS 252.204-70xx clauses are the discriminating terms. NIST 800-171 ALONE
# deliberately does NOT fire: Vibrant Emotional Health (a healthcare nonprofit)
# listed "SP 800-171" in an ordinary framework-familiarity line the same run.
# Capped to MIN_SCORE-1 rather than dropped because naming CMMC is evidence,
# not proof — a GRC consultancy or tooling vendor can name it too.
DIB_SIGNAL_RE = re.compile(r"\bcmmc\b|\bdfars\b|\b252\.204-70(?:12|19|20|21)\b", re.I)

# BARE-LIST CARVE-OUT. Datalab USA (a marketing-analytics firm)
# listed "HIPAA, NIST, ISO, SSAE 16, CMMC, etc." as one bullet and was capped as
# defense-adjacent. CMMC inside a plain list of OTHER frameworks is
# framework-familiarity noise, same shape as the Vibrant 800-171 line above.
# The exemption is deliberately narrower than the rule: it applies ONLY to CMMC
# (never DFARS), ONLY when >=2 other well-known frameworks sit in the same
# 150-char window, and ONLY when the whole JD carries no DoD-context term.
_DIB_LIST_FRAMEWORKS_RE = re.compile(
    r"\bhipaa\b|\bnist\b|\biso\b|\bssae\b|\bsoc\s*[123]\b|\bpci\b|\bgdpr\b|\bsox\b"
    r"|\bhitrust\b|\bfedramp\b|\bcis\b", re.I)
_DIB_CONTEXT_RE = re.compile(
    r"\bdod\b|department\s+of\s+defense|\bcui\b|controlled\s+unclassified"
    r"|800-171|defense\s+industrial\s+base|\bdib\b|\bfci\b|federal\s+contract\s+information"
    r"|prime\s+contractor|\bitar\b|\bdfars\b|c3pao|cmmc\s+(?:level|l)\s*[123]", re.I)

def _dib_signal(job):
    """Return the defense-industrial-base term the JD names (CMMC / DFARS), or
    None. Scans the untruncated JD, same as _clearance_required()."""
    txt = f"{job.get('title','')} {job.get('_full') or job.get('summary','')}"
    ctx_hit = bool(_DIB_CONTEXT_RE.search(txt))
    for m in DIB_SIGNAL_RE.finditer(txt):
        if m.group(0).lower() == "cmmc" and not ctx_hit:
            win = txt[max(0, m.start() - 150): m.end() + 40]
            others = {x.group(0).lower() for x in _DIB_LIST_FRAMEWORKS_RE.finditer(win)}
            if len(others) >= 2:
                continue            # bare framework-list mention, not DIB context
        return m.group(0)
    return None

# -- Application-window / deadline detection --------------------
# Motivating miss: a "Senior Associate, Compliance as a Service" req.
# The req was seven weeks stale and NOTHING in any date field said so: Lever
# published no date, the LinkedIn row was undated, and the posting still
# rendered live at fetch time. The expiry lived in the JD BODY - "The
# application window is anticipated to close on <date> and may be
# extended as needed." It was caught only by reading the JD by hand.
# Why this is higher-yield here than for a generic sweep: Colorado's Equal Pay
# for Equal Work Act REQUIRES CO postings to state an application deadline, so
# this text is disproportionately present in a Colorado-focused search.
# DELIBERATE NON-NEGATION: "and may be extended as needed" is Colorado
# boilerplate on nearly every compliant posting. Treating it as a negation
# would make the rule never fire. A stated past date drops.
APP_DEADLINE_CUE_RE = re.compile(
    r"(?:application\s+(?:window|period|deadline)"
    r"|deadline\s+(?:to|for)\s+appl(?:y|ication|ications)"
    r"|last\s+day\s+to\s+apply"
    r"|appl(?:y|ications?)\s+by"
    r"|applications?\s+(?:will\s+)?(?:be\s+)?(?:close|closes|closed|closing)"
    r"|accepting\s+applications\s+(?:through|until)"
    r"|(?:this\s+)?(?:posting|requisition)\s+(?:will\s+)?(?:close|closes|expires))",
    re.I)

# Open-ended postings: these state a cue phrase but no real cutoff.
_APP_DEADLINE_NEG_RE = re.compile(
    r"(?:until\s+filled|ongoing\s+basis|rolling\s+basis|no\s+(?:application\s+)?deadline"
    r"|remains?\s+open|continuous(?:ly)?\s+accept|accepted\s+on\s+an\s+ongoing)", re.I)

_DL_MONTHS = {"jan":1,"feb":2,"mar":3,"apr":4,"may":5,"jun":6,
              "jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12}
_DL_TEXT_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(\d{1,2})(?:st|nd|rd|th)?\s*,?\s+(\d{4})\b", re.I)
_DL_NUM_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")
_DL_ISO_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")

def _first_deadline_date(seg):
    """Earliest-positioned parseable date in seg, or None. A 4-digit year is
    REQUIRED - a bare 'June 24' with no year is ambiguous and must not drop."""
    best = None
    for rx, kind in ((_DL_TEXT_RE, "text"), (_DL_NUM_RE, "num"), (_DL_ISO_RE, "iso")):
        m = rx.search(seg)
        if not m:
            continue
        try:
            if kind == "text":
                mo = _DL_MONTHS[m.group(1)[:3].lower()]; d, y = int(m.group(2)), int(m.group(3))
            elif kind == "num":
                mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            dt = datetime(y, mo, d)
        except Exception:
            continue
        if best is None or m.start() < best[0]:
            best = (m.start(), dt)
    return best[1] if best else None

def _application_window_closed(job):
    """True when the JD states an application deadline that has already passed.
    Scans the UNTRUNCATED _full (falling back to summary) - the Aprio sentence
    sat in the closing block of the JD, the same region as the Rubrik
    clearance miss."""
    txt = job.get("_full") or job.get("summary", "") or ""
    if not txt:
        return False
    for m in APP_DEADLINE_CUE_RE.finditer(txt):
        if _APP_DEADLINE_NEG_RE.search(txt[max(0, m.start() - 80): m.end() + 140]):
            continue
        dt = _first_deadline_date(txt[m.end(): m.end() + 140])
        if dt is None:
            continue
        if dt.date() < datetime.now().date():
            job["_app_window_closed"] = dt.strftime("%Y-%m-%d")
            return True
    return False

# -- LinkedIn -> ATS resolution, measurement stage --------------
# JobSpy's LinkedIn scraper ALREADY parses the external apply URL out of the
# <code id="applyUrl"> block (_parse_job_url_direct) and returns it as
# job_url_direct - but only inside _get_job_details(), which runs only when
# fetch_description=True. That is exactly the DESC pass this sweep already
# runs, so the field costs ZERO additional requests. Both extraction sites
# discarded it. Fifth instance of the standing lesson, after is_remote,
# max_amount, Workday remoteType and linkedin_fetch_description.
# This stage only CAPTURES and MEASURES. It does not refetch: whether a
# per-job ATS refetch is worth building depends on what fraction of undated
# LinkedIn rows actually resolve to a supported ATS, which nobody knows yet.
_ATS_URL_PATTERNS = [
    ("greenhouse",     re.compile(r"(?:boards|job-boards)\.greenhouse\.io/([^/?#]+)", re.I)),
    ("lever",          re.compile(r"jobs\.lever\.co/([^/?#]+)", re.I)),
    ("ashby",          re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)", re.I)),
    ("smartrecruiters",re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([^/?#]+)", re.I)),
    ("workday",        re.compile(r"([a-z0-9\-]+)\.(wd\d+)\.myworkdayjobs\.com", re.I)),
    ("rippling",       re.compile(r"ats\.rippling\.com/([^/?#]+)", re.I)),
    ("jobvite",        re.compile(r"jobs\.jobvite\.com/([^/?#]+)", re.I)),
    ("icims",          re.compile(r"([a-z0-9\-]+)\.icims\.com", re.I)),
    ("taleo",          re.compile(r"([a-z0-9\-]+)\.taleo\.net", re.I)),
    ("successfactors", re.compile(r"career\d*\.successfactors\.(?:com|eu)", re.I)),
    ("workable",       re.compile(r"apply\.workable\.com/([^/?#]+)", re.I)),
    ("bamboohr",       re.compile(r"([a-z0-9\-]+)\.bamboohr\.com", re.I)),
]

def _classify_ats_url(url):
    """ATS name for a resolved apply URL, or None. Name only - slug/id parsing
    belongs to the refetch stage, which is deliberately not built yet."""
    if not url:
        return None
    for name, rx in _ATS_URL_PATTERNS:
        if rx.search(str(url)):
            return name
    return None


# -- Salary recovered from JD BODY TEXT ------------------------
# This once cost a full pre-read: a Denver "Security Analyst" scored 78 and
# reached the top of the list, but its band was $29.53-$36.09/hr =
# $61.4K-$75.1K annualized - the TOP ~$5K BELOW the floor. It survived because
# Workday returns salary in the JD BODY, not a structured field, so the row
# arrived with salary:"" and read as "unlisted -> neutral". Greenhouse, Lever
# and Ashby have the same hole. With 139 Workday tenants - now including large
# consumer-brand boards where junior sub-floor reqs are common - this is the
# highest-volume blind spot left in the salary gate.
# SAFETY: a JD is full of dollar amounts (401k match, tuition reimbursement,
# revenue, discounts). A bare "$" match would be a disaster, so a PAY CUE is
# REQUIRED within 160 chars BEFORE the figure. No cue, no parse.
_JD_PAY_CUE_RE = re.compile(
    # "Salary Transparency Range: $49,729.00 - $73,130.00" slipped the cue list: the pay-transparency template
    # wedges a word BETWEEN "salary" and "range". Optional filler now allowed.
    r"(?:hiring\s+range|pay\s+(?:transparency\s+)?range"
    r"|salary\s+(?:transparency\s+)?range|compensation\s+(?:transparency\s+)?range"
    r"|base\s+(?:pay|salary)|pay\s+band|target\s+salary|expected\s+(?:pay|salary|compensation)"
    r"|annual\s+salary|hourly\s+rate|salary\s+band|pay\s+rate|rate\s+of\s+pay"
    r"|compensation\s*(?:range|band)?\s*[:\-]|anticipated\s+salary)", re.I)
_JD_RANGE_RE = re.compile(
    r"\$?\s*([\d]{1,3}(?:,\d{3})*(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$?\s*"
    r"([\d]{1,3}(?:,\d{3})*(?:\.\d{1,2})?)")
_JD_HOURLY_RE  = re.compile(r"(?:per\s+hour|hourly|/\s*hr\b|an\s+hour|/hour)", re.I)
_JD_MONTHLY_RE = re.compile(r"(?:per\s+month|monthly|/\s*mo\b)", re.I)
_JD_ANNUAL_RE  = re.compile(r"(?:per\s+year|annual|annually|/\s*yr\b|a\s+year)", re.I)

def _backfill_salary_from_jd(job):
    """Populate job['salary']/['salary_max'] from the JD body when the source
    left them empty. Annualized. Returns True if it filled anything.

    PERIOD RESOLUTION: Arrow labels its band "Annual Hiring Range/Hourly Rate",
    so the surrounding words say BOTH annual and hourly and cannot decide it.
    Magnitude breaks the tie - a figure under 1000 is an hourly rate, which is
    the same assumption _sal_num() already makes. Monthly is honoured ONLY when
    stated explicitly, never inferred, because a wrong x12 invents a salary."""
    if str(job.get("salary") or "").strip() or str(job.get("salary_max") or "").strip():
        return False
    txt = job.get("_full") or job.get("summary", "") or ""
    if not txt:
        return False
    for cue in _JD_PAY_CUE_RE.finditer(txt):
        seg = txt[cue.end(): cue.end() + 160]
        m = _JD_RANGE_RE.search(seg)
        if not m:
            continue
        try:
            lo = float(m.group(1).replace(",", ""))
            hi = float(m.group(2).replace(",", ""))
        except Exception:
            continue
        if hi < lo or lo <= 0:
            continue
        window = txt[max(0, cue.start() - 60): cue.end() + m.end() + 60]
        if _JD_MONTHLY_RE.search(window) and not _JD_HOURLY_RE.search(window):
            mult = 12
        elif lo < 1000:
            mult = 2080          # magnitude wins; see docstring
        elif _JD_ANNUAL_RE.search(window) or lo >= 1000:
            mult = 1
        else:
            continue
        job["salary"] = f"{lo * mult:.0f}"
        job["salary_max"] = f"{hi * mult:.0f}"
        job["_salary_from_jd"] = True
        return True
    return False


# -- Dice TRUE posting date, from the detail page --------------
# The user caught this: Phoenix Cyber "Cybersecurity Analyst
# [JOB ID 20260804]" printed as 0d old and scored 78, but the posting is
# ELEVEN DAYS OLD and should have hard-dropped on stale-posting.
# NOT a scraper bug. The Dice SEARCH CARD only ever renders the word "Today" -
# verified against the live card, whose full token stream is
# ['Phoenix Cyber', '<title>', '<location>', 'Today', '<jd text>', 'Full-time'].
# There is no date attribute, no "posted N days ago", nothing. Dice's card shows
# LAST-TOUCHED, not ORIGINALLY-POSTED, so a staffing firm bumping a stale req
# resets the badge to "Today" for free. _dice_posted_on() parsed "Today"
# correctly; the deception is upstream of this code.
# The real date IS available: the detail page embeds a schema.org JobPosting
# ld+json block carrying datePosted, present in the PLAIN HTML with no JS
# needed (verified: datePosted 2026-08-07T21:05:01.000Z = exactly 11 days).
# Fetched LAZILY - only for Dice rows that already survived preflight - so this
# costs one request per surviving row, not one per row in the corpus.
UA_STRING = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
_DICE_DATEPOSTED_RE = re.compile(r'"datePosted"\s*:\s*"([0-9]{4}-[0-9]{2}-[0-9]{2})')

def _dice_true_posted_date(url, session=None):
    """Return the real ISO posting date from a Dice detail page, or '' if it
    cannot be determined. NEVER guesses - an empty return means UNKNOWN, which
    the freshness rule already treats as 'do not drop'."""
    if not url or "dice.com/job-detail" not in str(url):
        return ""
    try:
        get = (session or requests).get
        r = get(url, headers={"User-Agent": UA_STRING}, timeout=15)
        if r.status_code != 200:
            return ""
        m = _DICE_DATEPOSTED_RE.search(r.text)
        return m.group(1) if m else ""
    except Exception:
        return ""


# WORKDAY URL CARRIES THE GEOGRAPHY WHEN THE FIELD DOES NOT.
# Thomson Reuters "Governance and Compliance Analyst" reached 69 in one
# run with an EMPTY location field and an AI rationale praising it as a
# finance-sector hybrid role. The posting is in MEXICO CITY, and the URL said so
# the whole time:
#   .../job/Mexico-Mexico-City/Governance-and-Compliance-Analyst_JREQ203109
# resolve_wd_locations() only fills rows whose location is a collapsed
# "N locations" string, so a blank one was never repaired and _is_non_us_location
# short-circuits on blank before any other check runs. The decision layer then
# passed it for the RIGHT verdict on the WRONG grounds ("non-Denver hybrid"),
# which would have failed the moment a Mexico City role was listed as remote.
# Workday encodes the location as the path segment after /job/, dash-separated.
_WD_URL_LOC_RE = re.compile(r"/job/([^/]+)/", re.I)

def _wd_url_location(job):
    """Location recovered from a Workday job URL, or '' when unavailable."""
    for _u in (job.get("url",""), job.get("_dedup_url",""), job.get("_wd_detail_url","")):
        m = _WD_URL_LOC_RE.search(str(_u or ""))
        if m:
            seg = m.group(1).replace("-", " ").replace("_", " ").strip()
            # Workday repeats the country in the first token ("Mexico-Mexico-City",
            # "USA-Colorado-Denver"); collapse the duplicate for readability.
            parts = seg.split()
            if len(parts) > 1 and parts[0].lower() == parts[1].lower():
                seg = " ".join(parts[1:])
            return seg
    return ""

def _is_non_us_location(job):
    loc = (job.get("location") or "").strip()
    if not loc:
        # Blank field: fall back to the URL before concluding "not non-US".
        loc = _wd_url_location(job)
        if loc:
            job["_url_derived_location"] = loc
    if not loc: return False
    ll = loc.lower()
    if re.search(r"\b(united\s+states|usa|u\.s\.a?\.?|us\s+remote|remote\s*[-,]?\s*us)\b", ll):
        return False
    if US_STATE_RE.search(loc): return False          # US state present -> US
    m = re.match(r"\s*([A-Z]{3})\b", loc)             # Workday facility prefix
    if m and m.group(1) in NON_US_ISO3:
        # PHL/IND also read as US airport codes; demand the
        # facility shape for those two before calling the posting non-US.
        if not (m.group(1) in AMBIGUOUS_ISO3 and not WD_FACILITY_RE.match(loc)):
            return True
    return bool(NON_US_NAME_RE.search(ll))

# (2) FEDERAL SET-ASIDE / ASSESSOR BRANDING. Paragon Cyber Solutions scored 78
# while self-tagging "8a, EDWOSB, SDVOSB, CMMC-C3PAO" — small-business federal
# set-aside designations that mark a government-services shop as reliably as a
# name on DEFENSE_CONTRACTOR_BLOCKLIST, but nothing looked for them.
FED_SETASIDE_RE = re.compile(
    r"\b(8\(a\)|8a\s+(certified|firm|business)?|sdvosb|vosb|edwosb|wosb|hubzone"
    r"|c3pao|3pao\s+(firm|assessor)|cmmc[\s-]*(c3pao|ab|assessor|rp|certified\s+assessor)"
    r"|service[\s-]disabled\s+veteran|woman[\s-]owned\s+small\s+business"
    r"|federal\s+(solutions|services|programs|division|sector)\s*(llc|inc|group)?"
    r"|government\s+(solutions|services)\s*(llc|inc|group)?)\b",
    re.I)

# (3) WRONG-DISCIPLINE TITLES. Convera "Compliance Analyst" (AML/financial
# crime), Westerra "Operational Risk Analyst I" (banking ops risk), CoBank
# "Quantitative Risk Analyst" all matched TARGET_TITLES on the bare words
# "compliance analyst" / "risk analyst" and scored 51-61 with no InfoSec
# content whatsoever. These are business/financial risk, not InfoSec GRC.
TITLE_WRONG_DISCIPLINE_RE = re.compile(
    r"\b(operational\s+risk|quantitative\s+risk|credit\s+risk|market\s+risk"
    r"|liquidity\s+risk|model\s+risk|financial\s+crime|aml|bsa|sanctions"
    r"|trade\s+compliance|export\s+compliance|payment\s+integrity"
    r"|regulatory\s+compliance\s+analyst|lease\s+compliance|property\s+compliance)\b",
    re.I)

# (4) EXAM / TEST INTEGRITY. Pearson's "Specialist, Information Security" is
# Pearson VUE exam-security work — web monitoring for candidate impersonation,
# reviewing testing-session video for misconduct. Perfect InfoSec title, zero
# InfoSec content. Body-level check since the title is indistinguishable.
EXAM_INTEGRITY_RE = re.compile(
    r"\b(candidate\s+misconduct|test\s+(security|integrity|center|session)"
    r"|exam\s+(security|integrity|fraud)|proctor(ing|ed)?"
    r"|computer[\s-]based\s+testing|testing\s+session\s+video"
    r"|item\s+(bank|harvest)|braindump)\b",
    re.I)

# (5) SENIORITY BY LEVEL SUFFIX. Sutter's "Vulnerability Management Engineer
# III" scored 78 while requiring 9 years and naming Tenable One + ServiceNow VR.
# NEGATIVES had 7+/8+/10+ but no bare "9 years", and no notion that a III/IV
# suffix signals a band above analyst-tier.
TITLE_SENIOR_LEVEL_RE = re.compile(r"\b(iii|iv|3|4)\b\s*$|\b(iii|iv)\b", re.I)

# (6) FINANCIAL-CRIME COMPLIANCE IN THE BODY. Convera's "Compliance Analyst"
# (Denver, 58/100) is AML/CFT and sanctions-screening work at a cross-border
# payments firm. "Compliance Analyst" is a legitimate TARGET_TITLE, so the
# title guard cannot catch it — the discipline only shows in the description.
# Fires only when financial-crime markers are present AND no InfoSec framework
# marker is, so a bank's genuine InfoSec role that mentions BSA/AML in passing
# still comes through.
FINCRIME_BODY_RE = re.compile(
    r"\b(aml|cft|anti[\s-]money[\s-]laundering|financial\s+crime|sanctions\s+screening"
    r"|ofac|kyc|know\s+your\s+customer|suspicious\s+activity\s+report|sar\s+filing"
    r"|transaction\s+monitoring|fincen|bank\s+secrecy\s+act|currency\s+transaction\s+report)\b",
    re.I)
# (7) TITLE COLLISION ACROSS DISCIPLINES. "Compliance analyst" and "risk analyst" are legitimate TARGET
# TITLES, and they are also the job titles of entirely unrelated professions.
# Wellpath's "Compliance Analyst (Remote)" scored 65 and was medical
# coding/billing compliance — CPT/HCPCS/ICD-10-CM audits, AAPC/AHIMA
# credentials, claims and EMR workflow — with zero overlap with IT/security GRC.
# FINCRIME_BODY_RE already solved exactly this shape for AML work; this
# generalises that proven pattern to the other collision disciplines.
#
# THREE CONDITIONS, ALL REQUIRED, so a real security role can never be caught:
#   1. the TITLE carries no security qualifier (a "Security Compliance Analyst"
#      or "IT Risk Analyst" is never tested — Centene's "Security Compliance
#      Analyst II" must stay),
#   2. the BODY hits >= 2 markers of one foreign discipline (two, not one,
#      because a single stray word like "audit" or "claims" means nothing), and
#   3. the body carries NO InfoSec marker at all (INFOSEC_BODY_RE).
OFF_DISCIPLINE_BODY_RE = re.compile(
    # medical coding / billing / revenue cycle (the Wellpath case)
    r"\b(cpt\s*codes?|hcpcs|icd[\s-]*10|icd[\s-]*9|drg\b|aapc|ahima"
    r"|certified\s+professional\s+coder|medical\s+(coding|coder|biller|billing)"
    r"|revenue\s+cycle|claims?\s+(scrubbing|adjudication|submission)"
    r"|charge\s+capture|superbill|payer\s+contract|prior\s+authorization"
    # environmental / health & safety
    r"|osha|epa\s+regulations?|environmental\s+compliance|industrial\s+hygiene"
    r"|safety\s+compliance|hazardous\s+(waste|materials)|spcc|rcra"
    # manufacturing quality / life-science GxP
    r"|iso\s*9001|good\s+manufacturing\s+practice|\bgmp\b|\bgxp\b|\bcapa\b"
    r"|quality\s+management\s+system|batch\s+record|validation\s+protocol"
    # trade / customs (body-level companion to the existing title rule)
    r"|customs\s+(broker|clearance|entry)|harmonized\s+tariff|\bhts\s+code"
    r"|import\s+licens|export\s+licens|incoterms|country\s+of\s+origin"
    # legal / ethics / regulatory-filing compliance (the Centene Sr shape)
    r"|code\s+of\s+conduct|conflict\s+of\s+interest|regulatory\s+filings?"
    r"|licensure\s+(filing|renewal)|corporate\s+ethics|lobbying\s+disclosure"
    # insurance underwriting / actuarial
    r"|underwriting\s+guidelines?|actuarial|loss\s+ratio|claims?\s+reserv)\b",
    re.I)

# A title that says security ANYWHERE is exempt from the guard above.
SECURITY_TITLE_QUALIFIER_RE = re.compile(
    r"\b(security|cyber|infosec|information\s+assurance|it\s+risk|technology\s+risk"
    r"|vulnerability|soc|siem|iam|identity|grc|fedramp|privacy|threat|incident)\b", re.I)


def _off_discipline_body(job):
    """True when a GENERIC-titled row is plainly another profession's job."""
    title = str(job.get("title", "") or "")
    if SECURITY_TITLE_QUALIFIER_RE.search(title):
        return False, None
    body = (job.get("_full") or job.get("summary", "") or "")[:6000]
    if not body:
        return False, None
    if INFOSEC_BODY_RE.search(f"{title} {body}"):
        return False, None
    hits = {m.group(0).lower() for m in OFF_DISCIPLINE_BODY_RE.finditer(body)}
    if len(hits) >= 2:
        return True, sorted(hits)[:3]
    return False, None


INFOSEC_BODY_RE = re.compile(
    r"\b(nist|iso\s*27001|soc\s*2|fedramp|fisma|pci\s*dss|hitrust|cis\s+controls"
    r"|vulnerability\s+(management|scanning|assessment)|siem|security\s+control"
    r"|information\s+security|cybersecurity|cyber\s+security|penetration\s+test"
    r"|security\s+(posture|architecture|operations|incident))\b",
    re.I)


# REJECT VISIBILITY. This was passes_preflight() returning a
# bare bool, which meant a sweep could only ever show what SURVIVED. An
# over-aggressive filter therefore looked like a CLEANER report rather than a
# bug — precisely how the '4-6 years' regression would have presented if it
# had shipped. Now returns the name of the rule that fired (or None to pass),
# so drops can be printed and recall audited alongside precision.
# passes_preflight() is kept as a thin wrapper for existing callers/tests.
def preflight_reason(job):
    title = job.get("title","")
    if TITLE_EXCLUDE_RE.search(title):
        # See SENIOR-TITLE RESCUE above. Distinct reason codes so
        # the reject dump measures how much the rule is actually worth: how many
        # seniors die for a missing year count vs. a genuinely higher band.
        _v = _senior_title_verdict(title, f"{title} {job.get('summary','')}")
        if _v == "keep":
            _f, _c = _years_span(f"{title} {job.get('summary','')}")
            job["_senior_rescue_years"] = _f
            job["_senior_rescue_ceiling"] = _c
            # The first (thin-summary) pass may have set this; once
            # enrichment finds real years it is stale and printed a false "NO
            # year requirement" beside a real one.
            job.pop("_senior_unknown_band", None)
        elif _v == "no-years":
            # MEASURED FALSE POSITIVE, corrected. Replaying a set of real,
            # hand-vetted applications through preflight, exactly one died here
            # as senior-title-no-years: a "Senior Analyst, Cyber GRC" role a human
            # had judged worth applying to, deleted before anything looked at it.
            #
            # The original design said an absent year count must DROP, on the
            # reasoning that "if and only if we can SEE it" makes the rescue
            # self-limiting. Right instinct, wrong disposal: an unknown band is
            # an UNKNOWN, and this file's whole convention for a material unknown
            # is to surface it for a human, not to delete it. Deleting is what
            # made one run read to the user as an empty market.
            #
            # THE BAND NOUN IS THE WHOLE DISCRIMINATOR. Measured against 493
            # distinct historical drops: 113 were Denver-metro/remote, and
            # sorting them by hand, the split is almost perfectly clean.
            #   ANALYST head  -> real in-lane losses: Nelnet CyberSecurity Senior
            #     Analyst (Centennial CO), Janus Henderson Senior Identity
            #     Security Analyst (Denver), Comcast Senior Analyst Technical
            #     Security (Boulder), Zayo Senior Compliance & Audit Analyst
            #     (Remote USA), Claritev Sr. TPRM Security Analyst, Symetra Sr IT
            #     Risk Security Analyst, TridentCare Senior IT Security Analyst.
            #   CONSULTANT / ASSOCIATE / AUDITOR / SPECIALIST head -> noise:
            #     ~40 Deloitte / KPMG / Crowe / Baker Tilly / AWS "Senior
            #     Consultant" and "Senior Associate" rows, i.e. consulting
            #     delivery, which is a different job and not the target band.
            # _SENIOR_RESCUE_BAND_RE admits all six nouns because the
            # years-based rescue has hard evidence to lean on. This path has
            # none, so it gets the strictest noun only.
            if re.search(r"\banalysts?\b", title, re.I):
                job["_senior_unknown_band"] = True
                # Fall through — the clearance, defense-contractor, staffing and
                # non-US gates further down still run, so the TS/SCI, SAIC and
                # STAFFXPERT rows in that population are still caught on their
                # own merits. sweep_decide then routes survivors to REVIEW,
                # never to APPLY, because the band remains unknown.
            else:
                return "senior-title-no-years"
        elif _v == "out-of-band":
            return "senior-title-years"
        else:
            return "title-exclude"
    # Freshness rule; see MAX_POSTING_AGE_DAYS. Known-and-stale only:
    # _posting_age_days() returns None for an unpublished/unparseable date, and
    # None must never be treated as old.
    #
    # ** RETIRED — the hard drop is GONE. **
    # Reason: the number cannot mean the same thing on every site. A posting
    # date carries different semantics per source — Dice's search card shows
    # LAST-TOUCHED, so a firm bumping a stale req resets it to "Today"; Workday's
    # "Posted N Days Ago" is last-updated on enterprise reqs that routinely sit
    # open 30-60 days; Rippling/Greenhouse/Lever/Ashby publish no date at all;
    # and undated LinkedIn rows may skew FRESH rather than stale. One threshold
    # over a field with that much variance was dropping live reqs.
    #
    # This RESTORES the original design, still live in score_job():
    # posting age is a SOFT signal (-8 at 30d, -15 at 60d), never a hard drop.
    # "Sink, don't hide." The application-window-closed rule immediately below is
    # UNAFFECTED and still drops postings whose STATED deadline has passed —
    # that is a claim the employer made, not an inference from a timestamp.
    # MAX_POSTING_AGE_DAYS survives only for display/flag text.
    # See APP_DEADLINE_CUE_RE. A stated deadline that has already
    # passed, living in the JD BODY rather than any date field. This is the
    # Aprio class: undated by every source, still rendering live, seven weeks
    # expired. Runs again after JD enrichment, so a thin row that arrives
    # empty is re-checked once the real body is in hand.
    if _application_window_closed(job):
        return "application-window-closed"
    # EY floods the same "Cyber Threat Detection / Active Defense
    # Analyst" role across metros (Chicago, Minneapolis, ...), all non-Denver
    # Big-4 consulting and off-lane for a VM/GRC search. Repeats every run — drop at
    # source. Scoped to EY + threat/active-defense so "active defense" stays a
    # valid term for any other employer.
    _co = job.get("company","").lower()
    if ("ernst" in _co or _co.strip() in ("ey","ey llp","ey-parthenon")) and \
       re.search(r"active\s+defense|threat\s+detection", title, re.I):
        return "ey-threat-flood"
    # "Defense Cyber Analyst" (Nisga'a Tek, Honolulu) leaked past the
    # GOVT_BLOCKLIST text check, which had no defense-contractor terms. Title-level
    # guard for military/defense roles: "defense cyber" and "cyber defense" as a
    # ROLE title, plus explicit defense/warfare markers. Scoped so it doesn't catch
    # legit "active defense" (already EY-handled) or generic "defense-in-depth" JD
    # language. Note: "cyber defense analyst" is in TARGET_TITLES for full credit,
    # but a title that pairs it with military/agency markers should still drop —
    # this guard only fires on the militarized phrasings, not the civilian term.
    if re.search(r"\bdefense\s+cyber\b|\b(counterintelligence|warfighter|dod|c4isr|"
                 r"cyber\s+warfare|mission\s+defense|combatant\s+command)\b", title, re.I):
        return "defense-title"
    # Engineer titles pass only with an analyst-band signal
    if re.search(r"\bengineer(ing)?\b", title, re.I) and not ENGINEER_ALLOW_RE.search(title):
        return "engineer-title"
    if TITLE_OFFLANE_RE.search(title): return "off-lane-title"
    # "Data Loss Prevention" contains the substring "Loss
    # Prevention", so CHAOS Industries' "Cybersecurity Administrator, Data Loss
    # Prevention" was dropped twice as retail asset-protection. DLP is a core
    # infosec discipline. Exempt it before the physical-security check runs.
    if re.search(r"\b(data\s+loss\s+prevention|\bdlp\b)", title, re.I):
        pass
    elif TITLE_PHYSICAL_SEC_RE.search(title): return "physical-security-title"
    # Target titles its in-store asset-protection role "Target Security
    # Specialist" / "DC Target Security Specialist", which is indistinguishable from an
    # InfoSec title without company context. Five have surfaced across sweeps (Aurora,
    # Sheridan, Glendale, Fridley MN, plus a DC role); all passed on. Company-scoped so
    # a genuine Target InfoSec posting would still come through under a different title.
    if "target" in _co and re.search(r"security\s+specialist", title, re.I):
        return "target-asset-protection"
    # Physical-security roles that carry an InfoSec-looking title
    # ("Security Specialist" at Target/DCPA) only reveal themselves in the body.
    # Title-safe check: drop when the description is clearly guard/AP work.
    # Same DLP carve-out as the title check above: strip "data loss
    # prevention"/"DLP" from the blob before the physical-security body scan, or
    # an infosec DLP role gets caught by the bare "loss prevention" alternation.
    _blob = re.sub(r"\b(data\s+loss\s+prevention|dlp)\b", " ",
                   f"{title} {job.get('summary','')}", flags=re.I).lower()
    if re.search(r"\b(loss\s+prevention|asset\s+protection|shoplift|shrink\s+reduction"
                 r"|apprehension|guard\s+(post|duty|shift)|patrol\s+the|foot\s+patrol"
                 r"|cctv\s+monitor|visitor\s+screening|badge\s+desk|front\s+desk\s+security)\b",
                 _blob):
        return "physical-security-body"
    if SPIRE_FEDERAL_RE.search(title): return "spire-federal"
    # Spire's federal GRC role resurfaced as a bare "GRC Analyst"
    # (61/100) with the "Federal & Customer Programs" suffix stripped by the
    # aggregator, so the title-scoped guard above missed it. Spire has no Denver
    # office; its GRC/security roles sit with the DC federal team and require a
    # clearance. Company+discipline scoped so ordinary Spire roles still pass.
    if re.match(r"spire\b", _co) and re.search(
            r"\b(grc|security|compliance|risk|infosec|cyber)\b", title, re.I):
        return "spire-federal"
    # Federal set-aside / 3PAO-assessor branding, checked against
    # company AND summary (Paragon carried it in the company name itself).
    if FED_SETASIDE_RE.search(f"{_co} {job.get('summary','')[:600]}"): return "federal-setaside"
    # CLEARANCE / BACKGROUND-INVESTIGATION HARD DROP.
    # NARROWED to federal security clearances only (any other background
    # check is fine). History below is the earlier, broader rule.
    # It once treated ANY clearance, public trust, or federal background
    # investigation as a disqualifier, but nothing
    # enforced it: "public trust" sat in NEGATIVES as a soft -30, which only
    # sinks a role toward near-miss. Two live misses drove this. (1) Rubrik SOC
    # Security Analyst - FedRAMP: the JD ran 14,136 chars and every
    # disqualifier sat in the back half - "position risk" at 5,816, "standard
    # form 85" at 6,556, "tier 2" at 6,843, "public trust" at 6,851, "cjis" at
    # 7,256, "fingerprint" at 7,481 - all past the 4000-char summary cap, so
    # the scorer never saw them and it scored 78. (2) Constellation West: the
    # requirement was IN the title on ClearanceJobs/Haystack/Dice as "with
    # Security Clearance", but LinkedIn strips that suffix, so the title signal
    # was destroyed by the source rather than missed by a regex. Scans _full
    # (untruncated) when present, falling back to summary.
    if _clearance_required(job): return "clearance-required"
    # Non-US locations (Workday ISO facility codes + named metros)
    if _is_non_us_location(job): return "non-US"
    # Banking/financial-risk and trade-compliance titles that match
    # TARGET_TITLES on "risk analyst" / "compliance analyst" alone
    if TITLE_WRONG_DISCIPLINE_RE.search(title) and not re.search(
            r"\b(information\s+security|infosec|cyber|it\s+security|security)\b", title, re.I):
        return "wrong-discipline"
    # Exam/test-integrity work wearing an InfoSec title
    if EXAM_INTEGRITY_RE.search(f"{title} {job.get('summary','')[:1200]}"): return "exam-integrity"
    # AML / financial-crime compliance under a generic
    # "Compliance Analyst" title (cf. Convera). Drops only when the body is
    # financial-crime work with NO InfoSec framework content anywhere.
    _body = f"{title} {job.get('summary','')[:1500]}"
    if FINCRIME_BODY_RE.search(_body) and not INFOSEC_BODY_RE.search(_body):
        return "fincrime-compliance"
    # Same shape as the rule above, other disciplines. See
    # OFF_DISCIPLINE_BODY_RE. Separate reason code so the reject dump shows
    # which of the two fired.
    _off, _off_hits = _off_discipline_body(job)
    if _off:
        job["_off_discipline_hits"] = _off_hits
        return "wrong-discipline-body"
    # Allowlisted staffing firms skip ONLY the three staffing
    # drops below; every later rule still applies. See STAFFING_ALLOWLIST.
    _allow = _staffing_allowlisted(job)
    job["_staffing_allowlisted"] = _allow
    if not _allow:
        if any(f in job.get("company","").lower() for f in STAFFING_BLOCKLIST): return "staffing-firm"
        if _STAFFING_WORDS_RE.search(job.get("company","") or ""): return "staffing-firm"
        # Catches unnamed agencies and staffing relabels; see
        # STAFFING_LANGUAGE_RE. Separate reason code so the reject dump shows
        # which drops came from the name list vs the posting text.
        if _staffing_language(job): return "staffing-language"
    # CONTRACT RULES (approved freeze exception). Tag first so
    # the salary gate below and every printer can read it; recomputed on the
    # post-enrichment re-run, never trusted from a stale earlier pass.
    _ck = _contract_kind(job)
    job["_contract"] = _ck
    job["_contract_months"] = None
    job["_contract_len_unstated"] = False
    if _c2c_1099_only(job): return "contract-c2c-1099-only"
    if _ck == "contract":
        _cm = _contract_months(job)
        job["_contract_months"] = _cm
        if _cm is None:
            job["_contract_len_unstated"] = True
        elif _cm < CONTRACT_MIN_MONTHS:
            return "contract-too-short"
    if any(f in job.get("company","").lower() for f in DEFENSE_CONTRACTOR_BLOCKLIST): return "defense-contractor"
    # Colorado public employers are allowed; see _colorado_govt().
    _co_gov = _colorado_govt(job)
    job["_co_gov"] = _co_gov
    if not _co_gov and any(f in job.get("company","").lower() for f in GOVT_COMPANY_BLOCKLIST): return "govt-employer"
    # GOVT_COMPANY_BLOCKLIST named "state of colorado" and
    # "city of denver" literally, so State of Alaska, State of Michigan and
    # Arizona Department of Homeland Security all passed. Dice surfaces a lot
    # of state-government postings, so this became visible the moment that
    # source came back. Structural form instead of one name at a time.
    if not _co_gov and _govt_employer_name(job): return "govt-employer"
    # Public universities / K-12 districts count as public-sector
    # under the standing exclusion (private schools deliberately still pass)
    if not _co_gov and _is_public_education(job): return "public-education"
    if any(g in job.get("company","").lower() for g in GIG_BLOCKLIST): return "gig-platform"
    if any(s in job.get("company","").lower() for s in SPAM_BLOCKLIST): return "spam-board"
    if re.sub(r"[^a-z0-9 ]", "", job.get("company","").lower()).strip() in SPAM_EXACT:
        return "spam-board"
    if job.get("url","") in DEAD_URLS_CACHE: return "dead-url"
    text = f"{job.get('title','')} {job.get('summary','')}".lower()
    # Colorado public employers are checked against FEDERAL terms only.
    if any(g in text for g in (GOVT_FEDERAL_TERMS if _co_gov else GOVT_BLOCKLIST)): return "govt-text"
    # Canada wasn't excluded anywhere; a Mississauga on-site role
    # scored 77 and nearly passed as a match despite requiring a Canadian
    # office presence the user doesn't have work authorization/location for.
    # FALSE POSITIVE FOUND: "vancouver" and "ontario" are both
    # real US city names (Vancouver, WA; Ontario, CA) and this check had no
    # US-state guard, unlike _is_non_us_location() which already solved this
    # exact problem . A Liberty Mutual role in Vancouver, WA was
    # wrongly tagged "canada" in one sweep. Reuse the same guard here.
    loc_raw = job.get("location","")
    loc = loc_raw.lower()
    if not US_STATE_RE.search(loc_raw) and (
        "canada" in loc or re.search(
            r"\b(ontario|mississauga|toronto|quebec|montreal|vancouver|calgary|ottawa)\b", loc)):
        return "canada"
    # SALARY GATE REWRITE. Was: parse job["salary"] (which is only
    # JobSpy's min_amount) and drop if it fell under MIN_SALARY. That read the
    # BOTTOM of a posted range, so any wide enterprise band was killed on its
    # lowest number regardless of the top. Confirmed casualty: a fully remote
    # healthcare "Cybersecurity Analyst" at $72,800-$130,000, midpoint ~$101K —
    # dropped on the 72,800. It was found manually; the sweep never surfaced it.
    # Now: drop only when the TOP of the range is below the floor (a role that
    # cannot pay enough at any point). A band that merely STARTS low survives
    # and is left to scoring — consistent with the standing rule that the comp
    # floor is a flag for human judgment, not an auto-reject filter.
    def _sal_num(v):
        try:
            n = float(str(v).replace(",","").replace("$","").split()[0])
            return n * 2080 if n < 1000 else n
        except Exception:
            return None
    # Recover a band the source left in the JD body before gating.
    # Mutating here matches existing precedent in this function (_app_window_closed,
    # _senior_rescue_years) and guarantees EVERY path benefits, including the
    # post-enrichment re-run where a thin Workday row first gets its real text.
    _backfill_salary_from_jd(job)
    sal_min, sal_max = _sal_num(job.get("salary","")), _sal_num(job.get("salary_max",""))
    # SANITY-CLAMP A GARBAGE salary_max. Sutter Health "Cyber
    # Security Analyst IV - Incident Response" arrived as
    # salary=166400 / salary_max=500217120 - half a BILLION dollars, an
    # aggregator concatenation artifact. Harmless there (it scored 59), but the
    # gate below reads `top = sal_max or sal_min`, so ANY absurd max silently
    # disables the salary floor for that row: a genuinely $45K posting carrying
    # one parse artifact would sail through a check that exists to stop it.
    # Ignore an implausible max and fall back to the min rather than trusting it.
    _SAL_SANE_MAX = 1_000_000
    if sal_max is not None and sal_max > _SAL_SANE_MAX:
        job["_salary_max_discarded"] = sal_max
        sal_max = None
    top = sal_max or sal_min
    # CONTRACT PAY FLOOR, $50/hr on the TOP of the band, via the
    # same <1000 => x2080 annualization as everything else here. Must sit
    # ABOVE the near-floor branch: a $36/hr top annualizes to $74,880, which
    # that branch would otherwise KEEP as a near-floor row. Unlisted = neutral.
    if job.get("_contract") and top is not None and top < CONTRACT_MIN_HOURLY * 2080:
        return "contract-below-hourly-floor"
    if top is not None and top < MIN_SALARY:
        # Near-floor: keep it, tag it, let the scorer cap it into near-misses.
        if top >= MIN_SALARY * SALARY_NEAR_FLOOR_RATIO:
            job["_salary_near_floor"] = top
            return None
        return "salary-below-floor"
    return None

def passes_preflight(job):
    return preflight_reason(job) is None

# reason -> ['title — company', ...], populated during the sweep and printed
# in the report so an over-filtering rule is visible instead of silent.
PREFLIGHT_REJECTS = {}
REJECT_SHOW = 6   # examples printed per reason (counts always shown in full)

# Experience-bar parser. Replaces bare "N years" NEGATIVES,
# which could not distinguish a hard minimum from the top of a range. For a
# range ("4-6 years") the REQUIREMENT is the lower bound, so that is what gets
# compared; standalone forms ("9 years", "minimum of 8 years", "10+ years")
# are read directly. Penalty fires only when the minimum is 6+, i.e. clearly
# above the target experience band (see the penalty tiers below).
_YEARS_RANGE_RE = re.compile(r"(\d{1,2})\s*(?:-|\u2013|\u2014|to)\s*(\d{1,2})\s*\+?\s*years?", re.I)
# "plus" spelled out. One posting says "Requires 3 plus years of
# relevant experience"; the parser saw no year figure at all, so the row was
# flagged "the JD states NO year requirement anywhere" while stating one.
_YEARS_ANY_RE   = re.compile(r"(\d{1,2})\s*(?:\+|plus)?\s*(?:or\s+more\s+)?years?", re.I)

def _min_years_required(text):
    # DECODE ENTITIES FIRST. Workday ships "7 &#43; years"; the
    # parser never saw the 7 and the Danaher/IDT Sr. IT Compliance Analyst
    # (7+ yrs GRC, 5+ yrs UAM) read as "no year requirement" / a 5-year rescue.
    text = html.unescape(text or "")
    vals, consumed = [], []
    for mt in _YEARS_RANGE_RE.finditer(text):          # "4-6 years" -> requirement is 4
        try: vals.append(int(mt.group(1)))
        except ValueError: pass
        consumed.append((mt.start(), mt.end()))
    for mt in _YEARS_ANY_RE.finditer(text):            # standalone "9 years" / "10+ years"
        if any(s <= mt.start() < e for s, e in consumed): continue
        try: n = int(mt.group(1))
        except ValueError: continue
        vals.append(n)
    vals = [v for v in vals if 1 <= v <= 30]
    return min(vals) if vals else None

# ══════════════════════════════════════════════════════════════════════
# SENIOR-TITLE RESCUE. An audit showed TITLE_EXCLUDE_RE doing 61% of all
# preflight work (273 of 448 drops), which raised the question of whether a
# "Senior" title could be kept IF AND ONLY IF the posting actually shows a
# 3-5 year requirement. It can — but only with an upper-bound guard, because
# _min_years_required() returns the MINIMUM across the WHOLE text. A JD reading
# "Senior GRC Analyst ... 3+ years of SOC 2 exposure ... 10 years of security
# leadership" returns 3 and would rescue a decade-band role. So the rescue
# needs the span, not just the floor: keep only when the floor is <= 5 AND
# nothing anywhere in the text asks for more than 6.
#
# "If and only if we can SEE it" is the whole point, so an unparseable or
# absent year count DROPS exactly as before. That makes the rule self-limiting:
# it can only ever fire on rows carrying a real description (LinkedIn with
# fetch_description, Workday CXS, enriched ATS boards), never on a thin
# Indeed/Google title row where the seniority would be a guess.
# ══════════════════════════════════════════════════════════════════════
SENIOR_RESCUE_MAX_FLOOR = 5   # "3-5 years" -> floor 5 is the top of the target band
SENIOR_RESCUE_MAX_SPAN  = 6   # rejects "5-8", "6-8", and stray "10 years" lines

# Only the individual-contributor senior tier is rescuable. Manager/Director/
# Head/VP/Chief/Principal/Staff/Lead/Architect are different JOBS, not a longer
# tenure at an analyst job, and a low year count does not make them the target
# band -- cf. an "Information Security Officer" management req at $142k that
# asked for only 4 years.
_SENIOR_RESCUABLE = {"senior", "sr"}

# LANE SCOPE. First cut of the rescue keyed only on the seniority
# token, and a leak test caught two rows that had previously been masked by the
# title-exclude drop: "Senior Accountant" and "Licensed Sr. Security Officer"
# both sailed through preflight entirely. (Senior *Engineer* titles were caught
# downstream by engineer-title, but only by luck of rule order.) A rescue is an
# EXEMPTION, so it must be narrower than the rule it exempts: require BOTH a
# security/GRC domain word AND an analyst-band noun in the title. That keeps
# Sr. GRC Analyst / Senior IT Audit Analyst / Senior Compliance Analyst and
# rejects Senior Accountant (no domain), Sr. Security Officer (officer is not
# an analyst-band noun -- and note "Information Security Officer" is a real
# InfoSec title, which is exactly why TITLE_PHYSICAL_SEC_RE cannot simply
# blanket-match "security officer" to plug that hole at its own layer).
_SENIOR_RESCUE_DOMAIN_RE = re.compile(
    r"(information\s+security|infosec|cyber|security|grc|governance|compliance"
    r"|risk|vulnerability|audit|privacy|identity|access\s+management|iam"
    r"|assurance|controls?)\b", re.I)
_SENIOR_RESCUE_BAND_RE = re.compile(
    r"\b(analyst|specialist|associate|assessor|auditor|consultant)\b", re.I)

def _years_span(text):
    """(floor, ceiling) over every year figure in text, or (None, None)."""
    text = html.unescape(text or "")   # see _min_years_required
    vals, consumed = [], []
    for mt in _YEARS_RANGE_RE.finditer(text):
        for g in (1, 2):
            try: vals.append(int(mt.group(g)))
            except (ValueError, IndexError): pass
        consumed.append((mt.start(), mt.end()))
    for mt in _YEARS_ANY_RE.finditer(text):
        if any(s <= mt.start() < e for s, e in consumed): continue
        try: vals.append(int(mt.group(1)))
        except ValueError: continue
    vals = [v for v in vals if 1 <= v <= 30]
    return (min(vals), max(vals)) if vals else (None, None)

def _senior_title_verdict(title, text):
    """'keep'/'no-years'/'out-of-band' for a TITLE_EXCLUDE_RE hit, or None if
    the title is not a rescuable senior-IC title at all."""
    hits = {m.group(0).lower().rstrip(".") for m in TITLE_EXCLUDE_RE.finditer(title or "")}
    if not hits or not hits <= _SENIOR_RESCUABLE:
        return None
    if not (_SENIOR_RESCUE_DOMAIN_RE.search(title or "")
            and _SENIOR_RESCUE_BAND_RE.search(title or "")):
        return None          # off-lane senior -> falls through to title-exclude
    floor, ceiling = _years_span(text or "")
    if floor is None:
        return "no-years"
    if floor <= SENIOR_RESCUE_MAX_FLOOR and ceiling <= SENIOR_RESCUE_MAX_SPAN:
        return "keep"
    return "out-of-band"

# ══════════════════════════════════════════════════════════════════════
# THE 45% FIX. Of 11 false positives in the >=70 band across
# three sweeps, FIVE were non-Denver US roles whose work model the aggregator
# never stated: Sutter x2 (Sacramento), Elevance ("7 Locations"), FIS
# (Jacksonville), Summit Credit Union (Cottage Grove WI). All reached 72-78
# because the AI scorer treats an unknown work model as NEUTRAL (~7/10) — which
# is correct in isolation but let them lead the report as STRONG.
#
# A hard drop is NOT safe: plenty of genuinely remote roles list an HQ city in
# the location field. So this CAPS rather than drops — the posting lands in the
# near-miss list for a human glance instead of topping the match list.
# ══════════════════════════════════════════════════════════════════════
# COMMUTE AREA: the metro definition is a COMMUTE radius, not a map region —
# set in config (DENVER_METRO_RE / DENVER_METRO_BORDER_RE) to the towns that
# are actually reachable. A wider early version added towns with no transit
# service and let a role outside the real commute reach APPLY as "commutable".
# Towns at the edge of the radius live in DENVER_METRO_BORDER_RE and go to
# REVIEW, never APPLY and never an automatic PASS.
DENVER_METRO_RE = CFG.DENVER_METRO_RE
# The ~15-mile edge: reachable by transit but far enough that the exact site and
# route matter. County names are here too — a county alone (Jefferson,
# Douglas, Arapahoe, Adams) spans both sides of the line.
DENVER_METRO_BORDER_RE = CFG.DENVER_METRO_BORDER_RE
# REMOVED the blanket "|colorado|\bco\b" alternation that used to
# close this regex. It made EVERY Colorado location read as Denver metro, so
# Colorado Springs, Pueblo, Grand Junction, Fort Collins and Durango all
# skipped _needs_location_cap() entirely. Found via Constellation West
# "Cybersecurity Analyst-MID" (Colorado Springs, 72, led the match list): the
# Haiku rationale calling Colorado Springs "proximate to Denver metro
# (acceptable)" was blamed at first, but the deterministic rule agreed with it
# - _is_denver_metro("Colorado Springs, CO") returned True. Same bug class and
# same sign as the "Louisville KY" fix: silently EXEMPTING a
# non-commutable location from the cap. Consequence of the fix: a posting whose
# location is only "Colorado" or "CO" with no city no longer counts as metro
# and caps into near-misses when the work model is unstated - consistent with
# the blank-location decision (unknown geography gets a human glance,
# not a match slot).

# DENVER METRO NEEDS A STATE GUARD. Found while adding a fixture
# for Waystar's garbage remoteType: DENVER_METRO_RE matched "Louisville, KY"
# because Louisville is also a Denver-metro city (Boulder County). Same bug
# class as the Vancouver-WA / Ontario-CA "canada" false positive,
# but with the OPPOSITE sign — this one silently EXEMPTS out-of-state roles
# from the location cap instead of wrongly dropping them, so Louisville KY /
# Aurora IL / Parker TX / Brighton MA / Lakewood NJ / Littleton NH were all
# treated as commutable Denver metro. Rule: an explicitly named non-Colorado
# state wins over a shared city name; a bare city with no state stays
# permissive (better to surface and let the user judge than to hide).
def _is_denver_metro(loc):
    if not loc: return False
    if re.search(r"\b(co|colorado)\b", loc, re.I):
        return bool(DENVER_METRO_RE.search(loc))
    if US_STATE_RE.search(loc):                 # names some OTHER state explicitly
        return False
    return bool(DENVER_METRO_RE.search(loc))    # bare city, no state given

# Same state guard, for the ~15-mile transit edge. A town that is
# fully commutable is never also "borderline".
def _is_metro_borderline(loc):
    if not loc or _is_denver_metro(loc): return False
    if re.search(r"\b(co|colorado)\b", loc, re.I):
        return bool(DENVER_METRO_BORDER_RE.search(loc))
    if US_STATE_RE.search(loc):
        return False
    return bool(DENVER_METRO_BORDER_RE.search(loc))
# MISSED VARIANTS. Highmark Health's "Associate IT Audit Analyst"
# came through with location "PA, Working at Home - Pennsylvania" and was still
# capped to 69: the pattern had "work FROM home" but not "workING AT home", and
# "virtual" only as "virtual position". A remote healthcare audit role — squarely
# on-target — was invisible purely on phrasing. Widened to cover the common
# employer variants (Highmark, Cigna, CVS/Aetna and other health plans all use
# "Working at Home"; many use bare "Virtual").
REMOTE_SIGNAL_RE = re.compile(
    r"\b(remote|work(?:ing)?\s*(?:from|at)\s*home|wfh|telework|telecommut\w*"
    r"|fully\s+distributed|distributed\s+team|anywhere\s+in\s+the\s+u\.?s\.?"
    r"|100%\s*remote|remote[-\s]first|home[-\s]based|home\s+office"
    r"|virtual(?:\s+(?:position|role|office|us|u\.s\.?))?|field[-\s]based)\b", re.I)
# True national postings only — "7 Locations" / "Multiple Locations" deliberately
# do NOT exempt, since Elevance's "7 Locations" did not include Denver.
GENERIC_US_LOC_RE = re.compile(
    r"^\s*(united\s+states|usa|u\.s\.a?\.?|us|nationwide)\s*$", re.I)

# REMOTE-SIGNAL NOISE GUARD. Closes the long-documented weakness
# that REMOTE_SIGNAL_RE is a naive text match: a security JD is full of the word
# "remote" used as IT vocabulary, not as a work model. Guarantee Trust Life (Sep
# 9 run) is the worked example — "supports remote access controls" in a posting
# that requires on-site work in Elkhorn NE most days. Checked against the ~24
# characters following the match, same per-match shape as _CLR_NEG_RE.
# Deliberate non-triggers: "remote work", "remote workforce", "remote team",
# "remote employees", "remote-first" — those describe the work model.
_REMOTE_NOISE_RE = re.compile(
    r"^\W{0,3}(access|desktop|login|log[-\s]?in|session|connection|control"
    r"|device|endpoint|server|system|network|databas|site|office|facilit"
    r"|branch|location|wipe|monitoring|administration|troubleshoot|assistance"
    r"|hands|support\s+tools?)", re.I)
# An explicit denial outranks any positive mention anywhere in the body.
_NOT_REMOTE_RE = re.compile(
    r"\b(?:is\s+)?not\s+(?:a\s+)?remote\b|\bno\s+remote\b"
    r"|\bnot\s+remote[-\s]?eligible\b|\bremote\s+work\s+is\s+not\b", re.I)

def _remote_stated(blob):
    """True only when a remote mention describes the WORK MODEL, not IT plumbing."""
    if _NOT_REMOTE_RE.search(blob): return False
    for m in REMOTE_SIGNAL_RE.finditer(blob):
        if _REMOTE_NOISE_RE.match(blob[m.end():m.end() + 24]):
            continue                     # "remote access", "remote desktop" — noise
        return True
    return False

def _needs_location_cap(job):
    """True when a posting names a specific non-Denver US location and nothing
    anywhere in the listing says the role is remote."""
    # Trust the aggregator's STRUCTURED remote flag ahead of any
    # text guessing. This is the single highest-recall fix in the pipeline:
    # without it, a remote role listed under an HQ city was capped to
    # MIN_SCORE-1 and could never surface as a match (~71% of corpus affected).
    # THE FLAG IS NOT STRUCTURED. Read JobSpy's source before
    # trusting this again: jobspy/linkedin/util.py is_job_remote() is literally
    #     any(k in f"{title} {description} {location}".lower()
    #         for k in ["remote","work from home","wfh"])
    # — a bare substring scan with no word boundaries and no negation. Any JD
    # containing "remote access", "remote desktop", "our remote offices", or
    # even "this position is not remote" sets it True. An earlier comment
    # called it a STRUCTURED flag and gave it authority over every other check;
    # that premise was simply wrong. Confirmed live: Guarantee Trust Life
    # "IT Security Compliance Analyst" carried is_remote=True and
    # actually reads "required to work on-site in our Omaha-area (Elkhorn, NE)
    # office most days" — it reached the APPLY list on the strength of it.
    # Indeed's version (jobspy/indeed/util.py) ORs in a genuinely structured
    # attributes/chip check, so it keeps its exemption; LinkedIn has no
    # structured component at all and loses it. Recall is preserved by widening
    # REMOTE_SIGNAL_RE below to the full body, which tests the same text with
    # word boundaries and better phrases.
    if job.get("is_remote") is True and "linkedin" not in str(
            job.get("source", "")).lower():
        return False
    if re.search(r"remote|work\s*from\s*home|hybrid",
                 str(job.get("wfh_type","")), re.I): return False
    loc = (job.get("location") or "").strip()
    # STRUCTURED WORK MODEL beats text inference. Workday's
    # remoteType is authoritative where present. Policy: fully remote is
    # fine anywhere; HYBRID is fine ONLY in the commute metro; on-site is fine
    # only in the commute metro.
    # Cigna scored 78 as "work model unverified" while Workday plainly said
    # Hybrid in Philadelphia/2 Locations — that must cap.
    rt = str(job.get("remote_type","") or "").lower()
    if rt:
        if "remote" in rt and "hybrid" not in rt:
            return False                              # fully remote — never cap
        if "hybrid" in rt or "on-site" in rt or "onsite" in rt or "office" in rt:
            return not _is_denver_metro(loc)               # commutable only in Denver
    # A BLANK LOCATION IS UNKNOWN GEOGRAPHY, NOT NEUTRAL.
    # This used to `return False` and hand blank rows to the ghost heuristic,
    # but that heuristic tests employer legitimacy, not place — so nothing
    # checked geography at all and the row sailed through uncapped. Two
    # confirmed misses, both LinkedIn rows with an empty location field:
    # Quanteam Vulnerability & Patch Mgmt Analyst led one match list at
    # 78 (actually NYC metro, HYBRID) and Sylvan Inc. Information Security
    # Analyst scored 78  (actually on-site Detroit). In BOTH cases the
    # AI rationale itself said the location was unspecified and to verify it.
    # Blank now falls through to the same remote-signal check every other row
    # gets — a title or body saying remote still exempts it, anything else caps
    # to MIN_SCORE-1 for a manual glance. Structured remote flags above still
    # win, so a genuinely remote row with no location is unaffected.
    if GENERIC_US_LOC_RE.match(loc): return False   # national posting, no specific city
    if _is_denver_metro(loc): return False          # Denver metro / Colorado (state-guarded)
    # Widened from summary[:2500] to the full body. This is what
    # replaces LinkedIn's retired is_remote exemption: same text the flag
    # scanned, but word-bounded and phrase-aware instead of a bare substring.
    _body = job.get('_full') or job.get('summary','')
    blob = f"{loc} {job.get('title','')} {_body}"
    if _remote_stated(blob): return False   # remote WORK MODEL stated in the listing
    return True

# Posting-age parser. Handles Workday's human string
# ("Posted 17 Days Ago", "Posted 30+ Days Ago", "Posted Today"), JobSpy's
# date_posted (YYYY-MM-DD or datetime), and Greenhouse's ISO updated_at.
# Returns age in whole days, or None when the source gives us nothing.
_WD_AGE_RE = re.compile(r"posted\s+(\d+)\+?\s*days?\s*ago", re.I)
def _posting_age_days(val):
    if val is None: return None
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "nat"): return None
    low = s.lower()
    if "today" in low or "just posted" in low: return 0
    if "yesterday" in low: return 1
    m = _WD_AGE_RE.search(low)
    if m:
        try: return int(m.group(1))
        except ValueError: return None
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return max(0, (datetime.now() - d).days)
        except Exception: return None
    return None

def kw_score(title, summary, location="", company="", posted=""):
    text, tl = f"{title} {summary} {location} {company}".lower(), title.lower()
    score, reasons = 0, []
    for t in TARGET_TITLES:
        if t in tl: score += 45; reasons.append(f"title:{t}"); break
    if score == 0:
        # Added cyber/threat/incident/audit/assurance/infosec:
        # titles like "Cyber Defense Analyst" / "Threat Detection Analyst" /
        # "Incident Response Analyst" previously earned ZERO title points.
        sec = ["security","compliance","governance","risk","grc","soc",
               "vulnerability","cyber","threat","incident","audit","assurance","infosec"]
        ana = ["analyst","specialist","engineer","consultant","associate"]
        if any(w in tl for w in sec) and any(w in tl for w in ana):
            score += 25; reasons.append("partial-title")
    t1 = [k for k in TIER1 if k in text]; t2 = [k for k in TIER2 if k in text]
    score += min(len(t1)*6, 24); score += min(len(t2)*3, 12)
    if t1: reasons.append(f"T1:{','.join(t1[:3])}")
    if t2: reasons.append(f"T2:{','.join(t2[:2])}")
    sec_hit = [s for s in SECTOR_PRIORITY if s in text]
    if sec_hit:
        score += 6; reasons.append(f"sector-priority:{sec_hit[0]}")
    if "remote"   in text: score += 8
    if "denver"   in text or "colorado" in text: score += 10
    if "hybrid"   in text and ("denver" in text or "colorado" in text): score += 5
    if "full-time" in text or "fulltime" in text: score += 4
    _neg_hit = False
    _cg = _colorado_govt({"company": company, "location": location})  # 
    for neg in NEGATIVES:
        if _cg and neg in GOVT_PUBLIC_SECTOR_TERMS: continue
        if neg in text: score -= 30; reasons.append(f"NEG:{neg}"); _neg_hit = True; break
    if not _neg_hit:
        # YEARS BAR SOFTENED. Was a flat -30 at >=6, which treated
        # a "6 years preferred" line as equivalent to a hard disqualifier.
        # Posted year counts are usually a mile marker, not a gate, and
        # employers are commonly lenient when a candidate is close. For a
        # mid-level candidate, 6-7 is within arguing distance and should merely sink a
        # posting toward near-miss; 8+ is a genuinely different seniority band
        # and keeps the full penalty.
        _yrs = _min_years_required(text)
        if _yrs is not None:
            if _yrs >= 8:
                score -= 30; reasons.append(f"NEG:min-{_yrs}yrs")
            elif _yrs >= 6:
                score -= 12; reasons.append(f"stretch:min-{_yrs}yrs")
        # POSTING AGE as a soft signal, never a hard drop. JobSpy
        # already caps its own fetch at hours_old=168, so age only varies on
        # ATS-board postings, where the timestamp means "last updated" rather
        # than "stale" — enterprise reqs sit open 30-60 days routinely. A hard
        # 7-day cut would have dropped live remote healthcare roles (e.g.
        # Garner Health, updated 22 days before it surfaced). Sink, don't hide.
        _age = _posting_age_days(posted)
        if _age is not None:
            if _age >= 60:
                score -= 15; reasons.append(f"stale:{_age}d")
            elif _age >= 30:
                score -= 8;  reasons.append(f"aging:{_age}d")
    return max(0, min(100, score)), reasons

# The AI veto only fires when the model actually names a hard
# exclusion, not merely when it returns a low number.
# Same pattern minus the government/public-sector topic words,
# used for Colorado public employers so a rationale that merely mentions the
# employer is government cannot veto an allowed row.
AI_HARD_FLAG_NONGOV_RE = re.compile(
    r"clearance|ts/sci|top\s+secret"
    r"|federal[-\s]?set[-\s]?aside|set[-\s]?aside|non[-\s]?us|shift"
    r"|wrong[-\s]?discipline|below\s+floor|salary|staffing|recruiting\s+firm",
    re.I)
AI_HARD_FLAG_RE = re.compile(
    r"clearance|ts/sci|top\s+secret|public[-\s]?sector|government|govt"
    r"|federal[-\s]?set[-\s]?aside|set[-\s]?aside|non[-\s]?us|shift"
    r"|wrong[-\s]?discipline|below\s+floor|salary|staffing|recruiting\s+firm",
    re.I)

# AI_HARD_FLAG_RE above is deliberately LOOSE: it matches TOPIC
# words ("salary", "government", "shift"). That is safe there because it only
# ever runs as a guardrail on an already-low score (cs <= 25), where a false
# positive costs nothing. It CANNOT be reused on high scores — a rationale
# reading "salary is competitive" or "no government work involved" would kill a
# good match, which is precisely an earlier NEGATIVES regression repeated.
# This second pattern matches DISQUALIFICATION LANGUAGE rather than topics, so
# it fires only where the model affirmatively says the candidate is ruled out.
# CAPPED AI PENALTY. Final score was max(keyword, AI), so the AI
# could only ever PROMOTE: every negative it found (wrong location, tooling
# gap, wrong discipline, underleveled) was discarded whenever title keywords
# scored high. One run put two out-of-area roles at 95 and an on-site role at
# 90 — each with a rationale naming a location or discipline mismatch, one
# reading "Location penalty caps score" next to a 95 — while a remote,
# in-sector "excellent match" sat 6th at 88. History: full override (fs = cs)
# was too harsh on thin descriptions → max() → cs<=25 veto band. Both extremes failed in opposite
# directions; this is the middle path. The AI may now pull a score DOWN by at
# most AI_MAX_PENALTY, so a real mismatch costs rank without one bad Haiku call
# erasing a good posting.
# ** PROMOTION IS NOW REMOVED ENTIRELY (see the score-combination
# branch in run()). The AI can only ever lower a score. This comment's original
# closing line, "Promotion is still uncapped," no longer holds. **
AI_MAX_PENALTY = 20

# The original reason for max() was protecting postings the AI had little to go
# on. That protection is preserved: ai_score()'s prompt instructs Haiku to
# append the literal tag 'thin-desc', and tagged postings take no penalty.
# Fix: this was r"thin[-\s]?desc", which ALSO matched the prose
# phrase "thin description" that Haiku writes in ordinary rationale text. On
# the 12:19 run id.me held 90 with a rationale naming an on-site location
# mismatch AND two depth gaps, purely because the words "thin description"
# appeared in it. Match the hyphenated TAG only — prose like "Thin job
# description but title match compensates" (Planet Fitness, same run) must not
# buy immunity from the penalty.
AI_THIN_DESC_RE = re.compile(r"\bthin-desc\b", re.I)

AI_DISQUALIFIER_RE = re.compile(
    r"disqualif"                                    # disqualifying/disqualifier/disqualifies
    r"|hard\s+(?:\w+\s+){0,2}?(?:exclusion|exclude[sd]?|stop|blocker)"  # "hard LOCATION exclusion"
    r"|deal[-\s]?breaker"
    r"|\brule[sd]?\s+(?:\w+\s+)?out\b"
    r"|\bineligible\b|\bnot\s+eligible\b"
    r"|\bexclusion:\s*\w"
    r"|\bexcludes?\s+(?:him|her|them|the\s+candidate|this\s+candidate)",
    re.I)

# Negation guard. Haiku routinely writes the reassuring form
# ("no disqualifying factors", "nothing here rules him out"), which contains the
# disqualifier vocabulary while meaning the opposite. Without this, a clean
# strong match gets capped for saying it is clean.
AI_DISQUALIFIER_NEGATION_RE = re.compile(
    r"\b(?:no|not|nothing|none|without|isn't|is\s+not|aren't|are\s+not)\b"
    r"[\w\s,'\-]{0,24}?"
    r"(?:disqualif|hard\s+(?:\w+\s+){0,2}?exclusion|deal[-\s]?breaker|rule[sd]?\s+(?:\w+\s+)?out)",
    re.I)

def _ai_names_disqualifier(reason):
    """True only when the AI rationale AFFIRMATIVELY rules the candidate out.

    Deliberately biased toward NOT firing: this caps a posting out of the match
    band, and per the NEGATIVES lesson an over-eager filter costs far more
    (silently lost real matches) than an under-eager one (a bad posting leads the
    list with its rationale printed right beside it for a human to read).
    """
    if not reason:
        return False
    if AI_DISQUALIFIER_NEGATION_RE.search(reason):
        return False
    return bool(AI_DISQUALIFIER_RE.search(reason))

def ai_score(title, company, summary, location, salary="", co_gov=False):
    # The pause is enforced HERE as well as at the call site.
    # run() already skips the whole scoring stage, but this function is also
    # reachable from the test harness, from an ad-hoc import, and from any
    # future caller — and during a budget pause every one of those calls is a
    # guaranteed 400 that still costs a round trip and SDK retries. Defence in
    # depth: the switch belongs on the function that spends the money.
    if not AI_SCORING_ENABLED:
        return None, f"ai-paused-until-{AI_PAUSED_UNTIL}"
    if not ANTHROPIC_AVAILABLE or not ANTHROPIC_API_KEY: return None, "no key"
    prompt = (
        f'Score this job 0-100 for the candidate. Respond ONLY with JSON: {{"score":<int>,"reason":"<one sentence>"}}\n\n'
        f"CANDIDATE:\n{CANDIDATE}\n\nJOB:\nTitle: {title}\nCompany: {company}\n"
        f"Location: {location}\nSalary: {salary or 'not listed'}\n"
        + ("Employer class: COLORADO PUBLIC EMPLOYER (verified by rule) - ALLOWED, do not apply the "
           "government/public-sector exclusion.\n" if co_gov else "")
        + f"Description:\n{summary[:3500]}\n\n"
        "Scoring (0-100): role alignment 0-35, skills match 0-30, seniority 0-15, location 0-10, company quality 0-10.\n"
        "COMPANY QUALITY / SECTOR PREFERENCE: the candidate has a standing priority on healthcare and "
        "finance/banking/insurance employers. Score company quality 8-10 for hospitals, health systems, health "
        "insurers, health tech, banks, credit unions, insurers, asset managers, and fintech. Score 5-8 for other "
        "reputable private-sector employers (SaaS, tech, logistics, etc). This is a preference multiplier on top "
        "of role/skills fit, not a substitute for it — a poor role match at a bank still scores low overall.\n"
        "THIN/EMPTY DESCRIPTION: if the description is missing or very short, do NOT default low. Infer role "
        "alignment and skills from the TITLE against the candidate's six target roles (Cybersecurity Analyst, "
        "Information Security Analyst, Security Operations Analyst, SOC Analyst, Vulnerability Analyst, GRC "
        "Analyst); a clean title match to a target role should score role alignment high on its own. Add "
        "'thin-desc' to the reason.\n"
        "UNKNOWN IS NOT BAD: if the location does not state a work model (no remote/hybrid/on-site wording), "
        "treat location as NEUTRAL (~7/10) and add 'verify remote' to the reason — do NOT penalize. If salary "
        "is 'not listed', treat it as NEUTRAL — do NOT assume it is below floor.\n"
        "LOCATION: reward remote-US or Denver/Colorado (9-10); NEUTRAL (~7) if the work model is unknown; "
        "penalize (2-4) ONLY a role confirmed on-site/hybrid at a specific non-Denver location.\n"
        "PUBLIC EDUCATION: public universities, state colleges, community colleges, university systems and "
        "K-12 school districts OUTSIDE Colorado are public-sector employers and are excluded — score 0 and add "
        "'public-sector' to the reason. Colorado public schools, colleges and universities are ALLOWED. "
        "Private universities and private schools are NOT excluded and score normally.\n"
        "COLORADO GOVERNMENT IS ALLOWED: State of Colorado agencies, Colorado counties, cities, towns and "
        "special districts, Colorado public schools and colleges, and Colorado public authorities (Denver "
        "Health, RTD, Denver Water, Pinnacol, DIA) score normally on role and skills, company quality 6-8; do "
        "NOT add 'government' or 'public-sector' to the reason for them. FEDERAL government is still a hard "
        "exclusion even when located in Colorado (U.S. agencies, military, VA, federal labs such as NREL, NIST, "
        "NOAA). Government of any other state or locality is still excluded.\n"
        "HARD PENALTIES: federal security clearance required (Secret/TS/SCI, DOE Q/L)=0 — public trust, CJIS, "
        "fingerprint, drug and criminal background checks are NOT exclusions and must not be penalized,  federal or non-Colorado govt/public-sector=0, "
        f"CONFIRMED salary<${MIN_SALARY // 1000}K=0, staffing/recruiting "
        f"firm -25 EXCEPT the allowlisted firms ({', '.join(STAFFING_ALLOWLIST)}), which take NO staffing penalty; W-2 contract and contract-to-hire take NO penalty; EXPLICIT 5+ year hard requirement -15.\n"
        "DEPTH OVER KEYWORDS: read the DEPTH CALIBRATION and TOOLING NOT USED sections of the candidate profile "
        "and apply them. Security keyword overlap is NOT skills match. Roles whose core function is writing or "
        "reviewing production code, appsec/secure-SDLC, detection-as-code, SOAR/automation engineering, CI/CD "
        "pipeline ownership, malware reverse engineering, or professional penetration testing should score "
        "skills match LOW (0-10) and role alignment LOW even when they mention SIEM, MITRE ATT&CK, or "
        "vulnerability management. Add 'depth-gap' to the reason.\n"
        + (f"REQUIRED TOOLING THE CANDIDATE LACKS: if the JD REQUIRES {', '.join(TOOLING_GAPS)}, cap skills "
           "match at 10 and add 'tooling-gap' to the reason — the candidate cannot defend these in an interview.\n"
           if TOOLING_GAPS else "") +
        "WRONG DISCIPLINE: banking/securities REGULATORY compliance (Reg Z, RESPA, ECOA, fair lending, BSA/AML, "
        "deposit ops, loan administration, Series 7/24/66, FINRA) and ERP segregation-of-duties GRC are NOT "
        "information-security GRC. Score role alignment 0-8 and add 'wrong-discipline' to the reason.\n"
        "SHIFT WORK: any role stating overnight work, night shift, rotating shifts, or 24x7 shift coverage is a "
        "hard exclusion — score 0 and add 'shift' to the reason. NOTE: a plain on-call rotation is NOT a "
        "disqualifier and must NOT be penalized — on-call is normal and accepted for security operations roles.\n"
        "NON-US LOCATION: any role based outside the United States is a hard exclusion — score 0 and add "
        "'non-US' to the reason. Watch for Workday facility codes where the country is a 3-letter ISO prefix "
        "(e.g. 'BRA SAOP 215' is Sao Paulo Brazil, 'IND HYD' is Hyderabad India), and for named foreign metros. "
        "US-remote and Denver/Colorado are fine; a bare facility code you cannot resolve is NEUTRAL, not bad.\n"
        "FEDERAL SET-ASIDE / ASSESSOR SHOPS: companies branding themselves 8(a), SDVOSB, VOSB, WOSB, EDWOSB, "
        "HUBZone, CMMC C3PAO/assessor, or 'Federal Solutions/Services/Programs' are government-services firms "
        "even when no clearance is stated outright — score 0 and add 'federal-setaside' to the reason.\n"
        "EXAM / TEST INTEGRITY: roles about candidate misconduct, exam or test security, proctoring, testing-"
        "session video review, or computer-based-testing integrity are NOT information security, however the "
        "title reads. Score role alignment 0-8 and add 'wrong-discipline' to the reason.\n"
        "LEVEL SUFFIX: a title ending in III or IV, or any role requiring 6 or more years, sits above the "
        "candidate's analyst band — cap seniority at 3 and add 'seniority-gap' to the reason.\n"
        "AGGREGATOR STALENESS: LinkedIn and Indeed routinely surface reqs the employer has already closed. If "
        "the posting shows no requisition ID, no salary, and no location, treat it as unverified and cap the "
        "total at 65 so it cannot outrank a confirmed posting; add 'unverified' to the reason.\n"
        "CRITICAL — DO NOT AVERAGE AWAY A HARD PENALTY: if ANY hard exclusion above applies (federal security clearance, federal or "
        f"non-Colorado govt/public-sector, federal set-aside, non-US, shift work, confirmed salary under ${MIN_SALARY // 1000}K, wrong discipline), "
        "you MUST return a total score of 10 or less regardless of how well the title or skills otherwise match. "
        "A strong title match never rescues a hard exclusion."
    )
    try:
        client = _anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        msg = client.messages.create(model=CLAUDE_MODEL, max_tokens=150,
                                     messages=[{"role":"user","content":prompt}])
        raw = re.sub(r"```(?:json)?\s*|\s*```","",
                     "".join(b.text for b in msg.content if b.type=="text")).strip()
        d = json.loads(raw)
        return int(d["score"]), d["reason"]
    except Exception as e:
        return None, str(e)

def fetch_jobspy():
    if not JOBSPY_AVAILABLE: return []
    jobs = []
    for query in SEARCH_QUERIES:
        for location in LOCATIONS:
            try:
                is_remote = (location == "Remote")
                # Two passes (see JOBSPY_SITES_DESC above):
                #   (a) indeed+google at full result count, no per-job fetch
                #   (b) linkedin at a lower cap WITH descriptions, since a
                #       LinkedIn row is otherwise title-only and unscoreable.
                # A failure or timeout in either pass is isolated so the other
                # still contributes — previously one timeout skipped the whole
                # query/location via `continue`.
                _passes = [
                    dict(sites=JOBSPY_SITES_FAST, n=RESULTS_PER_QUERY,
                         desc=False, timeout=90),
                    dict(sites=JOBSPY_SITES_DESC, n=LINKEDIN_RESULTS,
                         desc=True,  timeout=LINKEDIN_TIMEOUT),
                ]
                _dfs = []
                for _p in _passes:
                    _is_li = "linkedin" in _p["sites"]
                    if _is_li and _LI_BREAKER_TRIPPED:
                        continue
                    try:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                            fut = ex.submit(scrape_jobs,
                                site_name=_p["sites"], search_term=query,
                                google_search_term=(f"remote {query} jobs posted in last week" if is_remote
                                                    else f"{query} jobs near {location} posted in last week"),
                                location="USA" if is_remote else location,
                                is_remote=is_remote, results_wanted=_p["n"],
                                hours_old=168, country_indeed="USA",  # was 72; on-demand runs >3 days apart permanently missed the gap
                                linkedin_fetch_description=_p["desc"],
                                # 30 -> 50 miles. This is FREE
                                # recall: the radius is a parameter on a query
                                # that is already being made, so it adds no
                                # requests, no sleep, and no runtime, unlike
                                # adding a LOCATIONS entry (which multiplies
                                # 47 queries x 2 passes and costs ~6 min of
                                # sleep alone). 30 miles clipped the far metro
                                # — Longmont is 35 and Castle Rock 28 — and
                                # aggregator radius handling is inconsistent
                                # enough that suburb rows were arriving only
                                # when the employer happened to geocode to
                                # Denver. Search wide, decide narrow: anything
                                # this pulls in beyond the commute is still
                                # judged by DENVER_METRO_RE and the decision
                                # layer, which is where "commutable" is defined.
                                distance=50 if not is_remote else None)
                            try:
                                _dfs.append(fut.result(timeout=_p["timeout"]))
                                if _is_li: _li_result(True)
                            except concurrent.futures.TimeoutError:
                                print(f"  ⏱ Timeout: {query}/{location} [{','.join(_p['sites'])}]")
                                if _is_li: _li_result(False)
                    except Exception as _e:
                        print(f"  ⚠️  JobSpy pass ({query}/{location}/{','.join(_p['sites'])}): {_e}")
                        if _is_li: _li_result(False)
                _rows = []
                for _df in _dfs:
                    if _df is None or _df.empty: continue
                    _rows.extend(r for _, r in _df.iterrows())
                for row in _rows:
                    t, c = _cell(row,"title"), _cell(row,"company")
                    if not t: continue   # blank company kept; decide() sends it to REVIEW
                    jobs.append({"title":t,"company":c,
                        "location":_cell(row,"location"),
                        "url":_cell(row,"job_url"),
                        # JobSpy already parses LinkedIn's external
                        # apply URL during the DESC pass (see _classify_ats_url);
                        # it was discarded here. Additive field: job["url"] is
                        # untouched, so make_id() hashes exactly as before and
                        # no --fresh is needed.
                        "apply_url":_cell(row,"job_url_direct"),
                        "summary":_cell(row,"description")[:4000],"_full":_cell(row,"description"),
                        "salary":_cell(row,"min_amount"),
                        # Max_amount was discarded at every
                        # extraction site, so the salary gate only ever saw the
                        # BOTTOM of a posted range. One remote healthcare req
                        # ($72,800-$130,000, remote, healthcare) was hard-dropped
                        # as "salary-below-floor" on the 72,800 alone.
                        "salary_max":_cell(row,"max_amount"),
                        # Posting age (soft signal, never a drop)
                        "date_posted":_cell(row,"date_posted"),
                        # ROOT-CAUSE FIX for 0-match sweeps. JobSpy
                        # returns a structured is_remote flag (and
                        # work_from_home_type) and BOTH were discarded here.
                        # Aggregators routinely list a remote role under the
                        # employer's HQ city, so _needs_location_cap had to
                        # guess "remote" from thin summary text and capped ~71%
                        # of the corpus to MIN_SCORE-1 — a genuinely remote
                        # non-Denver role could never become a match.
                        "is_remote":_cell_bool(row,"is_remote"),
                        "wfh_type":_cell(row,"work_from_home_type"),
                        "employment_type":_norm_employ(row.get("job_type")),
                        "source":str(row.get("site","JobSpy")).capitalize()})
                time.sleep(8 if "linkedin" in JOBSPY_SITES else 4)
            except Exception as e: print(f"  ⚠️  JobSpy ({query}/{location}): {e}")
    # Was `for location in LOCATIONS` (Denver + Remote), doubling
    # this loop to 26 combos. These are national health systems/companies
    # with no local Denver presence signal worth searching separately —
    # Remote alone covers them and halves this loop's runtime.
    for company in COMPANY_WATCH:
        location = "Remote"
        if True:
            try:
                is_remote = (location == "Remote")
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                    fut = ex.submit(scrape_jobs,
                        # Drop LinkedIn once the breaker trips
                        site_name=(["indeed", "google"] if _LI_BREAKER_TRIPPED
                                   else ["indeed", "linkedin", "google"]),
                        search_term=f"{company} security",
                        google_search_term=f"{company} security analyst jobs posted in last 7 days",
                        location="USA" if is_remote else location,
                        is_remote=is_remote, results_wanted=WATCH_RESULTS,
                        hours_old=168, country_indeed="USA",
                        distance=30 if not is_remote else None)
                    try: df = fut.result(timeout=90)
                    except concurrent.futures.TimeoutError:
                        print(f"  [timeout] {company}/{location}"); continue
                if df is None or df.empty: continue
                for _, row in df.iterrows():
                    t, c = _cell(row,"title"), _cell(row,"company")
                    if not t: continue   # blank company kept; decide() sends it to REVIEW
                    jobs.append({"title":t,"company":c,
                        "location":_cell(row,"location"),
                        "url":_cell(row,"job_url"),
                        # JobSpy already parses LinkedIn's external
                        # apply URL during the DESC pass (see _classify_ats_url);
                        # it was discarded here. Additive field: job["url"] is
                        # untouched, so make_id() hashes exactly as before and
                        # no --fresh is needed.
                        "apply_url":_cell(row,"job_url_direct"),
                        "summary":_cell(row,"description")[:4000],"_full":_cell(row,"description"),
                        "salary":_cell(row,"min_amount"),
                        # Max_amount was discarded at every
                        # extraction site, so the salary gate only ever saw the
                        # BOTTOM of a posted range. One remote healthcare req
                        # ($72,800-$130,000, remote, healthcare) was hard-dropped
                        # as "salary-below-floor" on the 72,800 alone.
                        "salary_max":_cell(row,"max_amount"),
                        # Posting age (soft signal, never a drop)
                        "date_posted":_cell(row,"date_posted"),
                        # ROOT-CAUSE FIX for 0-match sweeps. JobSpy
                        # returns a structured is_remote flag (and
                        # work_from_home_type) and BOTH were discarded here.
                        # Aggregators routinely list a remote role under the
                        # employer's HQ city, so _needs_location_cap had to
                        # guess "remote" from thin summary text and capped ~71%
                        # of the corpus to MIN_SCORE-1 — a genuinely remote
                        # non-Denver role could never become a match.
                        "is_remote":_cell_bool(row,"is_remote"),
                        "wfh_type":_cell(row,"work_from_home_type"),
                        "employment_type":_norm_employ(row.get("job_type")),
                        "source":f"Watch:{company}"})
                time.sleep(6)
            except Exception as e: print(f"  [warn] Watch ({company}/{location}): {e}")
    return jobs

# SILENT SOURCE DEATH. Both fetchers did `if status != 200:
# continue`, so an API that had stopped answering entirely printed a calm
# "0 raw" indistinguishable from "searched, found nothing." Dice and Built In
# Colorado had BOTH been dead on one run and nothing said so. A source
# that returns nothing is now loud, and carries the diagnosis with it.
def _report_dead_source(label, jobs, bad_status, note=""):
    if jobs: return
    codes = ", ".join(f"{c}×{n}" for c, n in sorted(bad_status.items())) or "no HTTP errors"
    print(f"  ❌ {label} returned 0 jobs across all queries ({codes}).")
    if note: print(f"     → {note}")
    print(f"     → This is a BROKEN SOURCE, not an empty search. Fix or remove it.")

# DICE REBUILT AS AN HTML SCRAPER. The JSON API is GONE, not
# gated: /v1/dhi/jobs/search and /v2/dice/jobs/search both return AWS API
# Gateway's {"message":"Missing Authentication Token"}, which is what Gateway
# emits for an UNMATCHED ROUTE - identical with and without an x-api-key, so no
# key recovers it. www.dice.com/jobs, however, is fully server-rendered: 34
# cards for one query, carrying title, company, location, posted-age,
# employment type AND a full salary RANGE.
# Bonus: Dice is the only source besides JobSpy that reliably ships salary_max,
# so these rows get a real top-of-band instead of falling back to the minimum.
# BRITTLENESS: this parses markup, not an API. _report_dead_source() still
# fires loudly if the selectors stop matching, which is the signal to re-probe.
_DICE_EMPLOY = {"full-time", "part-time", "contract", "third party",
                "contract to hire", "internship", "temporary", "c2c"}
_DICE_SAL_RE = re.compile(
    r"(?:USD|\$)\s*([\d,]+(?:\.\d+)?)\s*(?:-|to|–)\s*([\d,]+(?:\.\d+)?)", re.I)
_DICE_AGE_RE = re.compile(r"(\d+)\s*d(?:ays?)?\s*ago", re.I)
# Multipliers to annualize a Dice band. "per year" and anything unlabelled
# stay at 1x; _sal_num() then sees a real annual figure and passes it through.
_DICE_PERIOD = {"per hour": 2080, "hour": 2080, "per month": 12, "month": 12,
                "per week": 52, "week": 52, "per day": 260, "day": 260}

def _dice_posted_on(tok):
    """Dice prints relative ages ('Today', 'Yesterday', '3d ago'). Convert to
    an ISO date so _posting_age_days() and the 7-day rule work unchanged.
    Returns '' when unparseable - which must read as UNKNOWN, never as old."""
    s = str(tok).strip().lower()
    if not s:
        return ""
    if s.startswith("today") or "just posted" in s:
        d = 0
    elif s.startswith("yesterday"):
        d = 1
    else:
        m = _DICE_AGE_RE.search(s)
        if not m:
            return ""
        d = int(m.group(1))
    return (datetime.now() - timedelta(days=d)).strftime("%Y-%m-%d")

_DICE_ARIA_RE = re.compile(r"^\s*view details for\s+", re.I)

def _dice_card_fields(card):
    """Pull one Dice search card into the sweep's row shape.

    Dice serves TWO card layouts and a positional parse silently
    SWAPS company and title on the second one:
      A) [data-testid=job-card-company-name] present -> [title, company, loc, ...]
      B) that element ABSENT                         -> [company, title, loc, ...]
    Layout B produced rows like company="Childrens Healthcare of Atlanta",
    title="Childrens Healthcare of Atlanta" - which would corrupt scoring,
    _role_key() and tracker matching. The card LINK's aria-label carries the
    title in BOTH layouts ("View Details for <title>"), so title comes from
    there and company is then whichever of the first two tokens is not it.
    Layout B also ships the full JD text as a long trailing token - captured as
    summary/_full so the clearance, staffing-language and govt-text rules have
    something to read instead of an empty string."""
    link = (card.select_one('a[data-testid="job-search-job-card-link"]')
            or card.select_one('a[href*="/job-detail/"]'))
    if not link:
        return None
    href = str(link.get("href") or "")
    toks = [x.strip() for x in card.get_text("~", strip=True).split("~") if x.strip()]
    toks = [x for x in toks if x not in ("•", "·")]
    if len(toks) < 3:
        return None

    aria = _DICE_ARIA_RE.sub("", str(link.get("aria-label") or "")).strip()
    # Strip Dice's trailing "(<uuid>)" / "(21d ago)" tag, whether or not the
    # closing paren survived truncation. Narrow ON PURPOSE: real titles end in
    # parentheses all the time ("... (Remote)", "... (Identity & SecOps)"), so
    # only a hex id or an age is removed.
    aria = re.sub(r"\s*\((?:[0-9a-f]{8,}|\d+\s*d\b)[^)]*\)?\s*$", "", aria).strip()
    # Prefer the token: it is never truncated, whereas aria-label can be.
    title = next((c for c in toks[:2]
                  if c and aria.lower().startswith(c.lower()[:20])), "")
    if not title:
        title = aria or toks[0]

    co_el = card.select_one('[data-testid="job-card-company-name"]')
    if co_el:
        company = co_el.get_text(" ", strip=True)
    else:
        company = next((x for x in toks[:2] if x != title), "")

    rest = [x for x in toks if x not in (title, company)]
    loc = rest[0] if rest else "Denver, CO"

    posted, employ, smin, smax, desc = "", "", "", "", ""
    for tok in rest:
        low = tok.lower()
        if len(tok) > 200:
            if not desc: desc = tok
            continue
        if not posted:
            posted = _dice_posted_on(tok)
        if not employ and low in _DICE_EMPLOY:
            employ = tok
    for tok in toks:                          # salary may sit inside the JD text
        m = _DICE_SAL_RE.search(tok)
        if m and not smin:
            # ANNUALIZE HERE, do not lean on _sal_num()'s "n<1000
            # means hourly" heuristic. Dice publishes MONTHLY bands for public
            # employers (State of Alaska: "USD 4,372.50 - 4,591.50 per month"),
            # and 4372 is >1000, so _sal_num would read it as a $4.4K SALARY and
            # drop the row on salary-below-floor for the wrong reason.
            # Match the period word that FOLLOWS the band, longest phrase first
            # and within 24 chars, so a JD mentioning several rates cannot pull
            # the wrong multiplier (State of Alaska's monthly band annualized
            # x52 instead of x12 when this was a plain substring test).
            tail = tok.lower()[m.end(): m.end() + 24]
            mult = next((v for k, v in sorted(_DICE_PERIOD.items(),
                                              key=lambda kv: -len(kv[0]))
                         if k in tail), 1)
            try:
                smin = f"{float(m.group(1).replace(',', '')) * mult:.0f}"
                smax = f"{float(m.group(2).replace(',', '')) * mult:.0f}"
            except Exception:
                smin = smax = ""
    if not title or not company or title == company:
        return None
    return {"title": title, "company": company,
            "location": loc or "Denver, CO",
            "url": "https://www.dice.com" + href if href.startswith("/") else href,
            "summary": desc[:4000], "_full": desc,
            "salary": smin, "salary_max": smax,
            "posted_on": posted, "employment_type": employ, "source": "Dice"}

# SECOND DICE PASS FOR CONTRACT ROLES (follow-on to the contract policy). The search URL hard-coded
# employmentType=FULLTIME, so most contract/C2H cards never reached the
# contract rules (probe: "GRC Analyst", Denver 30 mi - FULLTIME 6 cards,
# CONTRACTS 16). Dropping the filter instead was rejected: pageSize=20 is per
# request, so contract cards would compete with full-time cards for the same
# 20 slots and could push real full-time leads out. A separate pass keeps
# full-time coverage identical; seen_ids dedupes cards both passes return.
# Cost: one extra request per query (~47) at the existing 4s spacing.
DICE_EMPLOYMENT_TYPES = ("FULLTIME", "CONTRACTS")

def fetch_dice():
    jobs, seen_ids, _bad = [], set(), {}
    session = requests.Session()
    session.headers.update({
        "User-Agent":"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
        "Accept":"text/html,application/xhtml+xml", "Referer":"https://www.dice.com/jobs"})
    for query, _etype in [(q, e) for q in SEARCH_QUERIES for e in DICE_EMPLOYMENT_TYPES]:
        try:
            url = ("https://www.dice.com/jobs"
                   f"?q={requests.utils.quote(query)}&location=Denver%2C+CO"
                   "&radius=30&radiusUnit=mi&page=1&pageSize=20"
                   f"&filters.postedDate=SEVEN&filters.employmentType={_etype}")
            resp = session.get(url, timeout=25)
            if resp.status_code != 200:
                _bad[resp.status_code] = _bad.get(resp.status_code, 0) + 1
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            cards = soup.select('[data-testid="job-card"]')
            if not cards:
                _bad["no-cards"] = _bad.get("no-cards", 0) + 1
                continue
            for card in cards:
                row = _dice_card_fields(card)
                if not row:
                    continue
                if row["url"] in seen_ids:
                    continue
                seen_ids.add(row["url"])
                jobs.append(row)
            time.sleep(4)
        except Exception as e: print(f"  ⚠️  Dice ({query}): {e}")
    _report_dead_source("Dice", jobs, _bad,
        "The JSON API is retired (API Gateway 'Missing Authentication Token' = "
        "unmatched route, not a missing key). This poller scrapes the "
        "server-rendered www.dice.com/jobs cards instead - a 'no-cards' count "
        "means the MARKUP changed and the selectors need re-probing. Dice is "
        "also reachable via the Dice MCP connector for manual checks.")
    return jobs

# BUILT IN COLORADO REMOVED. api.builtin.com
# is a blanket 405 on every path/method (edge/WAF block on the host), and the
# HTML fallback cannot substitute: every search parameter tried - search, q,
# keywords, query, f[0] - returns the SAME unfiltered 25-job page, because the
# filtering is client-side JS. The only remaining route was paginating the whole
# Colorado board and filtering locally: ~100+ requests for a board whose Denver
# tech employers are already largely covered by ATS_BOARDS. Not worth the
# request budget or the fragility. If it is ever revived, the poller lived here
# and is preserved in job_sweep.py.bak_aug16_dice.

# ── Direct ATS pollers (first-party feeds; freshest data; self-verifying) ────
# Best-guess board slugs. fetch_ats() tries Greenhouse → Lever → Ashby →
# SmartRecruiters for each and keeps whatever returns data, so a wrong slug
# simply yields nothing — never a false lead. Slugs that print a ✓ on a run are
# confirmed; fix or drop any that stay silent. Big healthcare/bank enterprises
# (Workday/iCIMS) won't appear here — that's a separate phase 2 poller.
# Confirmed (slug, ats) — discovered live 2026-06. fetch_ats() calls only the
# matching API per board, in parallel. Add new boards by running _discover.py.
# Big healthcare/bank enterprises on Workday/iCIMS are handled by fetch_workday().
ATS_BOARDS = CFG.ATS_BOARDS

ATS_TITLE_KEYWORDS = [
    "security","cyber","infosec","information security","security operations",
    "soc analyst","grc","governance, risk","vulnerability","threat","appsec",
    "secops","identity","incident response","penetration","detection",
    # The gate had no standalone risk/compliance/audit/assurance,
    # which silently dropped the entire GRC/TPRM lane from every direct board.
    # Confirmed against real applications: Alkami "Risk Analyst — Third-Party
    # Risk Mgmt", Modivcare "IT Governance & Compliance Analyst", and BofA
    # "Evaluation Analyst" would ALL have failed the old gate. Financial-risk
    # noise from these broader words is handled by the new ATS_NEG entries.
    "risk","compliance","audit","assurance","governance",
    "third party","third-party",
]

ATS_NEG = [
    "security officer","security guard","security supervisor","security sergeant",
    "security lieutenant","security dispatch","public safety","loss prevention",
    "patrol","campus safety","armed","unarmed","security ambassador","gate officer",
    "safety officer","security manager - physical","dispatch","monitor security",
    # Noise guards for the new standalone risk/compliance/audit
    # title keywords: financial/regulatory lanes that wear analyst titles but
    # have zero cyber content (the Perseus failure mode), plus QA and hotel
    # night-audit noise. ATS_POS_OVERRIDE still rescues anything clearly infosec.
    "credit risk","market risk","model risk","liquidity risk","actuarial",
    "fraud risk","insurance risk","aml","bsa analyst","kyc","sanctions",
    "anti-money","trade compliance","tax compliance","hr compliance",
    "payroll","environmental compliance","clinical compliance",
    "billing compliance","coding compliance","revenue integrity",
    "quality assurance","qa analyst","qa engineer","night audit",
    # Retirement/ERISA plan compliance (cf. Ascensus false positive),
    # legal/business conflicts-of-interest review (cf. Transamerica), and broad
    # enterprise risk management with no security qualifier. These are description-
    # level guards backing the title-level TITLE_OFFLANE_RE additions; ATS_POS_OVERRIDE
    # below still rescues any posting whose text is clearly infosec/cyber.
    "retirement plan","erisa","conflicts review","conflicts of interest",
    "conflicts analyst","plan compliance","benefits compliance",
]
ATS_POS_OVERRIDE = [
    "information security","cyber","infosec","ciso","chief information security",
]

def _ats_title_ok(title):
    # normalize whitespace (Workday titles often use non-breaking spaces \xa0)
    tl = " ".join((title or "").lower().split())
    if not any(k in tl for k in ATS_TITLE_KEYWORDS):
        return False
    # drop physical-security / guard roles unless clearly infosec
    if any(n in tl for n in ATS_NEG) and not any(p in tl for p in ATS_POS_OVERRIDE):
        return False
    return True

# GREENHOUSE TEXT WAS NEVER TAG-STRIPPED. Greenhouse's board API
# returns `content` HTML-ESCAPED ("&lt;p&gt;..."), so re.sub("<[^>]+>") matched
# nothing and every Greenhouse row carried entity-escaped markup as its summary
# AND its _full body — MEASURED on 150 rows across 12 boards: all 150
# markup-heavy, kw_score changes on 40, parsed years change on 31 (e.g. a
# "Security Operations Analyst" with a real 2-year bar read as no years at all).
# It also burned roughly half the 4,000-char summary and the AI prompt's 3,500
# chars on tags. Decode once, turn block tags into newlines (so newline-bounded
# patterns keep their meaning), strip tags, decode again for text entities.
def _html_to_text(raw):
    t = html.unescape(str(raw or ""))
    t = re.sub(r"(?i)</(?:p|li|h[1-6]|div|tr|ul|ol)>|<br\s*/?>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t\r\f\v\xa0]+", " ", t)
    t = re.sub(r" ?\n ?", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()

# EMPLOYMENT TYPE: the source already answers it. JobSpy exposes
# `job_type` (Indeed/LinkedIn/Google), Lever `categories.commitment`, Ashby
# `employmentType`, Dice a card tag. Only Dice was captured, and the Dice value
# was read solely by the staffing-language scan. The All IT Solutions "IT
# Security Specialist" (Indeed, APPLY 76) was a CONTRACT posting and the
# sweep had no way to know. Seventh instance of the standing "check the source
# schema" lesson. Judged in sweep_decide.employment_flag().
# PANDAS NaN LEAK. JobSpy hands back DataFrame rows; a missing
# cell is float('nan') (or pd.NaT for dates), which is TRUTHY, so the old
# `str(row.get(k,"") or "")` idiom turned it into the literal string "nan".
# An Indeed row for AppFolio arrived with company "nan", the tracker check
# looked for an employer called "nan", found none, and the row reached APPLY
# despite a confirmed pass on file. The same idiom covered every JobSpy field,
# and bool(nan) made a missing is_remote read as True.
def _cell(row, key):
    v = row.get(key, "")
    if v is None or (isinstance(v, float) and v != v) or not v:
        return ""
    s = str(v).strip()
    return "" if s.lower() in ("nan", "nat", "none", "null") else s

def _cell_bool(row, key):
    v = row.get(key)
    if v is None or (isinstance(v, float) and v != v):
        return None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("", "nan", "nat", "none", "null"): return None
        return s in ("true", "1", "yes")
    return bool(v)

def _norm_employ(v):
    s = "" if v is None else str(v).strip()
    return "" if s.lower() in ("", "nan", "none", "null") else s

def _try_greenhouse(slug, s):
    out = []
    try:
        r = s.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
                  params={"content":"true"}, timeout=15)
        if r.status_code != 200: return out
        for j in (r.json().get("jobs") or []):
            t = str(j.get("title","") or "")
            if not _ats_title_ok(t): continue
            locd = j.get("location") or {}
            loc = locd.get("name","") if isinstance(locd, dict) else ""
            out.append({"title":t,"company":slug,"location":str(loc or ""),
                "url":str(j.get("absolute_url","") or ""),
                "summary":_html_to_text(j.get("content"))[:4000],"_full":_html_to_text(j.get("content")),
                "salary":"","source":f"Greenhouse:{slug}",
                # Greenhouse exposes updated_at; feeds the soft
                # age signal. NOTE: on ATS boards this is "last updated", not
                # "first posted" — which is exactly why age must never be a
                # hard drop here.
                "date_posted":str(j.get("updated_at","") or "")})
    except Exception: pass
    return out

def _try_lever(slug, s):
    out = []
    try:
        r = s.get(f"https://api.lever.co/v0/postings/{slug}",
                  params={"mode":"json"}, timeout=15)
        if r.status_code != 200: return out
        for j in (r.json() or []):
            t = str(j.get("text","") or "")
            if not _ats_title_ok(t): continue
            cats = j.get("categories") or {}
            out.append({"title":t,"company":slug,
                "location":str(cats.get("location","") or ""),
                "url":str(j.get("hostedUrl","") or ""),
                "summary":str(j.get("descriptionPlain","") or "")[:4000],"_full":str(j.get("descriptionPlain","") or ""),
                "salary":"","source":f"Lever:{slug}",
                "employment_type":_norm_employ(cats.get("commitment"))})
    except Exception: pass
    return out

def _try_ashby(slug, s):
    out = []
    try:
        r = s.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                  params={"includeCompensation":"true"}, timeout=15)
        if r.status_code != 200: return out
        for j in (r.json().get("jobs") or []):
            t = str(j.get("title","") or "")
            if not _ats_title_ok(t): continue
            out.append({"title":t,"company":slug,
                "location":str(j.get("location","") or ("Remote" if j.get("isRemote") else "")),
                "url":str(j.get("jobUrl") or j.get("applyUrl") or ""),
                "summary":str(j.get("descriptionPlain","") or "")[:4000],"_full":str(j.get("descriptionPlain","") or ""),
                "salary":"","source":f"Ashby:{slug}",
                "employment_type":_norm_employ(j.get("employmentType"))})
    except Exception: pass
    return out

def _try_smartrecruiters(slug, s):
    out = []
    try:
        r = s.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                  params={"limit":100}, timeout=15)
        if r.status_code != 200: return out
        for j in (r.json().get("content") or []):
            t = str(j.get("name","") or "")
            if not _ats_title_ok(t): continue
            locd = j.get("location") or {}
            city = locd.get("city","") if isinstance(locd, dict) else ""
            ref = str(j.get("id") or "")
            out.append({"title":t,"company":slug,"location":str(city or ""),
                "url":f"https://jobs.smartrecruiters.com/{slug}/{ref}",
                "summary":"","source":f"SmartRecruiters:{slug}"})
    except Exception: pass
    return out

def _try_rippling(board_id, s):
    # Unauth JSON API confirmed live (undocumented publicly, but
    # this is what the career page itself calls client-side). No description
    # field in the listing endpoint — would need a per-job detail call to get
    # one, skipped here for cost like SmartRecruiters above.
    out = []
    try:
        page = 0
        while page < 5:  # 5*50=250 jobs ceiling, plenty for a single company
            r = s.get(f"https://ats.rippling.com/api/v2/board/{board_id}/jobs",
                      params={"page":page,"pageSize":50}, timeout=15)
            if r.status_code != 200: break
            data = r.json()
            items = data.get("items") or []
            for j in items:
                t = str(j.get("name","") or "").strip()
                if not _ats_title_ok(t): continue
                locs = j.get("locations") or []
                loc = str(locs[0].get("name","") or "") if locs else ""
                out.append({"title":t,"company":board_id,"location":loc,
                    "url":str(j.get("url","") or ""),
                    "summary":"","source":f"Rippling:{board_id}"})
            if page >= (data.get("totalPages",1) - 1): break
            page += 1
    except Exception: pass
    return out

def _try_jobvite(slug, s):
    # No public JSON API (Jobvite's real API needs a customer key),
    # but the /jobs career page is server-rendered HTML with the full listing
    # in a <table class="jv-job-list">. Regex-parsed since it's a stable,
    # simple structure — no description available on this page.
    out = []
    try:
        r = s.get(f"https://jobs.jobvite.com/{slug}/jobs", timeout=15)
        if r.status_code != 200: return out
        rows = re.findall(
            r'<a href="(/'+re.escape(slug)+r'/job/[^"]+)">([^<]+)</a>\s*</td>\s*'
            r'<td class="jv-job-list-location">(.*?)</td>', r.text, re.S)
        for href, title, locblob in rows:
            t = str(title or "").strip()
            if not _ats_title_ok(t): continue
            loc = re.sub(r"\s+"," ", re.sub("<[^>]+>"," ", locblob)).strip(" ,")
            out.append({"title":t,"company":slug,"location":loc,
                "url":f"https://jobs.jobvite.com{href}",
                "summary":"","source":f"Jobvite:{slug}"})
    except Exception: pass
    return out

def _retry_session():
    """Session with UA headers + retry on transient failures (429/5xx)."""
    s = requests.Session()
    s.headers.update({"User-Agent":"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36",
                      "Accept":"application/json","Content-Type":"application/json"})
    try:
        from urllib3.util.retry import Retry
        from requests.adapters import HTTPAdapter
        retry = Retry(total=2, backoff_factor=0.5,
                      status_forcelist=(429,500,502,503,504),
                      allowed_methods=frozenset(["GET","POST"]))
        ad = HTTPAdapter(max_retries=retry, pool_maxsize=16)
        s.mount("https://", ad); s.mount("http://", ad)
    except Exception:
        pass  # retry support is best-effort; plain session still works
    return s

def fetch_ats():
    fns = {"greenhouse":_try_greenhouse, "lever":_try_lever,
           "ashby":_try_ashby, "smartrecruiters":_try_smartrecruiters,
           "rippling":_try_rippling, "jobvite":_try_jobvite}
    def _work(board):
        slug, ats = board
        s = _retry_session()
        try: return slug, ats, fns[ats](slug, s)
        except Exception: return slug, ats, []
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for slug, ats, found in ex.map(_work, ATS_BOARDS):
            if found:
                print(f"   \u2713 {slug}: {len(found)} via {ats}")
                jobs += found
    return jobs

# ── Workday enterprise poller (big health systems / payers / banks) ──────────
# Workday companies don't expose Greenhouse-style feeds; this hits the official
# CXS endpoint. Add a target by pasting its careers URL (seen in your browser):
#   https://bannerhealth.wd108.myworkdayjobs.com/Careers -> ("bannerhealth","wd108","Careers")
# Leave dc="" to auto-probe common Workday pods. Confirmed entries discovered live.
WORKDAY_TARGETS = CFG.WORKDAY_TARGETS
# Wd501 and wd504 added. Both were already in use by targets in
# the list above (graco.wd501, cambiahealth.wd504) while being absent from this
# enumeration list, so any discovery pass driven by WORKDAY_DCS was structurally
# blind to them. Workday keeps minting new DC numbers; when a company is known
# to be on Workday but every DC here returns 422, suspect a missing DC and
# scrape the careers page for the literal URL rather than concluding "no board".
WORKDAY_DCS = ["wd1","wd3","wd5","wd10","wd12","wd101","wd103","wd105","wd108","wd501","wd504"]
# Added compliance / risk analyst / cyber searchText passes;
# the title gate + new ATS_NEG entries absorb the extra noise these pull in.
WORKDAY_QUERIES = ["security", "GRC", "vulnerability", "compliance", "risk analyst", "cyber"]

# COLLAPSED LOCATION STRINGS. Workday's LISTING endpoint returns
# locationsText as "2 Locations" / "4 Locations" whenever a req spans more than
# one site, and every location rule downstream reads that literal string. So a
# posting in Mexico City reads as "4 Locations" and the non-US rule cannot fire;
# a remote req enumerating 21 eligible states reads as "2 Locations" and nothing
# checks whether Colorado is among them. Both happened in a single run:
# Rockwell's Cloud Vulnerability Management Analyst (4 Mexican cities) reached
# near-misses instead of dropping, and Blue Cross NC IT Governance Analyst
# reached the MATCH list at 78 while being ineligible in Colorado.
# The DETAIL endpoint carries the real list in `location` + `additionalLocations`
# — fifth instance of the standing "the source already answers the question"
# lesson, after is_remote / max_amount / remoteType / linkedin_fetch_description.
WD_COLLAPSED_LOC_RE = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)

def _wd_locations_from_info(info):
    """Full location list from a CXS jobPostingInfo payload."""
    locs = [str(info.get("location") or "").strip()]
    locs += [str(x).strip() for x in (info.get("additionalLocations") or [])]
    return [l for l in locs if l]

def resolve_wd_locations(jobs, session=None, timeout=12):
    """Replace collapsed 'N Locations' strings with the real list, in place.
    Runs BEFORE preflight so the non-US and location rules see real geography.
    Only touches Workday rows that are actually collapsed, so the cost is a
    handful of GETs, not one per posting. Never raises."""
    s = session or requests
    hit = 0
    for job in jobs:
        if not WD_COLLAPSED_LOC_RE.match(str(job.get("location",""))): continue
        url = job.get("_wd_detail_url")
        if not url: continue
        try:
            r = s.get(url, timeout=timeout)
            if r.status_code != 200: continue
            info = r.json().get("jobPostingInfo") or {}
        except Exception:
            continue
        locs = _wd_locations_from_info(info)
        if not locs: continue
        job["_wd_all_locations"] = locs
        job["location"] = "; ".join(locs)
        hit += 1
    if hit: print(f"  \U0001f30e Resolved {hit} collapsed Workday location string(s) to full lists")
    return jobs

# STATE ELIGIBILITY. Remote reqs routinely enumerate the states
# they can hire into, and Colorado is often absent. This has killed two
# strong leads: one with ~46 states and no CO, and Blue Cross NC (21- and
# 26-state lists, no CO). Note BCBSNC's widest tier (28 locations) DOES
# include Colorado, so this must be judged PER REQ — never blocklist an employer.
# Deliberately a CAP, not a drop, matching the location/salary precedent: the
# list may be partial, and the user should still see the role with the reason shown.
_CO_RE = CFG.WORKDAY_HOME_STATE_RE

def _wd_enumerated_states_exclude_colorado(job):
    locs = job.get("_wd_all_locations") or []
    if len(locs) < 5: return False          # not an enumerated state list
    remoteish = sum(1 for l in locs if re.search(r"remote|virtual|work from home", l, re.I))
    if remoteish < len(locs) * 0.6: return False   # a multi-office list, not a remote-state list
    return not any(_CO_RE.search(l) for l in locs)

def _wd_apply_url(host, site, ext):
    """Human apply-page URL for a Workday posting.

    Workday's CXS `externalPath` is SITE-RELATIVE ("/job/<Facility>/<Title>_JR#"),
    so the site segment has to be re-inserted. host + ext alone is a 404.
    """
    return f"{host}/{site}{ext}"

def _wd_dedup_url(host, ext):
    """Historical (pre-Aug-13-2026) URL string, kept ONLY as the make_id() input
    so fixing the display URL does not invalidate the seen-jobs cache."""
    return host + ext

def _workday_pull(tenant, dc, site, s):
    base = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    host = f"https://{tenant}.{dc}.myworkdayjobs.com"
    out, seen = [], set()
    for q in WORKDAY_QUERIES:
        offset = 0
        while offset < 120:  # was 60; giant tenants (Cigna/Humana) return more
            try:
                r = s.post(base, json={"appliedFacets":{}, "limit":20,
                           "offset":offset, "searchText":q}, timeout=20)
            except Exception: break
            if r.status_code != 200: break
            try: data = r.json()
            except Exception: break
            posts = data.get("jobPostings") or []
            if not posts: break
            for p in posts:
                t = str(p.get("title","") or "")
                if not _ats_title_ok(t): continue
                ext = str(p.get("externalPath","") or "")
                # WORKDAY URL BUG. externalPath is SITE-RELATIVE
                # ("/job/<Facility>/<Title>_JR#####-1"); the human apply page is
                # host + "/" + site + externalPath. Concatenating host + ext
                # produced a 404 for EVERY Workday match this script has ever
                # printed. Confirmed live against woodward/wd5:
                #   host+ext            -> 404
                #   host+"/woodward"+ext -> 200
                # The CXS _wd_detail_url below was always right because it
                # already interpolates {site}, which is why JD enrichment and
                # location resolution worked while the printed link did not.
                url = _wd_apply_url(host, site, ext)
                # Dedup identity must NOT move when the display URL is fixed:
                # make_id() hashes the URL, so switching forms would make every
                # cached Workday posting look brand new and re-scored through
                # the paid API. Keep hashing the historical string.
                dedup_url = _wd_dedup_url(host, ext)
                if url in seen: continue
                seen.add(url)
                # Store the CXS detail-endpoint URL alongside the
                # human apply-page URL. Workday's listing/search API never
                # returns a description, so every Workday job used to reach
                # the scorer with summary="". This detail URL (confirmed live
                # against pru/wd5) is fetched lazily and only for gray-zone
                # matches — see enrich_thin_summary() / run().
                detail_url = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}{ext}"
                out.append({"title":t,"company":tenant,
                    "location":str(p.get("locationsText","") or ""),
                    "url":url,"summary":"","salary":"","source":f"Workday:{tenant}",
                    "_wd_detail_url":detail_url,"_dedup_url":dedup_url})
            offset += 20
            time.sleep(0.3)
    return out

WORKDAY_MIN_OK_RATIO = 0.7   # below this share of tenants, print a collapse warning

def fetch_workday():
    def _work(target):
        tenant, dc, site = target
        s = _retry_session()
        dcs = [dc] if dc else WORKDAY_DCS
        for d in dcs:
            try: res = _workday_pull(tenant, d, site, s)
            except Exception: res = []
            if res:
                return tenant, d, site, res
        return tenant, dc, site, []
    jobs, _empty = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for tenant, d, site, res in ex.map(_work, WORKDAY_TARGETS):
            if res:
                print(f"   \u2713 {tenant} ({d}/{site}): {len(res)}")
                jobs += res
            else:
                _empty.append(tenant)
    # WORKDAY VISIBILITY. Per-tenant errors are swallowed and a 0-row tenant
    # never printed, so one run silently got 11 of 140 tenants (157 rows vs ~2,000; normal is
    # 125-130 tenants). Always print the count; shout below the ratio.
    _ok = len(WORKDAY_TARGETS) - len(_empty)
    print(f"   Workday: {_ok}/{len(WORKDAY_TARGETS)} tenants returned rows "
          f"({len(_empty)} empty or failed)")
    if _ok < WORKDAY_MIN_OK_RATIO * len(WORKDAY_TARGETS):
        print(f"   \u26a0\ufe0f  WORKDAY COVERAGE COLLAPSE \u2014 only {_ok} of {len(WORKDAY_TARGETS)} "
              f"tenants returned rows (normal 125-130). Errors are swallowed per tenant, so this "
              f"is usually a network/DNS blip or blocking; Workday results this run are INCOMPLETE. "
              f"Silent: {', '.join(_empty[:12])}{' ...' if len(_empty) > 12 else ''}")
    return jobs

# ── Gray-zone JD enrichment ─────────────────────────────────────
# Root cause of a strong role scoring 51 instead of 78: LinkedIn/Workday
# sources reach ai_score() with summary="" — a title-only guess. The
# scoring-fairness patch made that guess fairer, but a real JD read is still
# better than a guess. This does the read, bounded so it can't blow up runtime:
# only Workday jobs (reliable detail endpoint, no bot-blocking) whose initial
# keyword score lands in the gray zone get a real fetch, capped at ENRICH_CAP
# per run. LinkedIn/Indeed are deliberately excluded — those hosts block
# scripted fetches at scale (confirmed ROBOTS_DISALLOWED), so attempting it
# would add latency and failures for no reliable gain.
ENRICH_CAP = 40
ENRICH_GRAY_LO, ENRICH_GRAY_HI = 35, 61  # below: already dropped; above: already a clean match

def enrich_thin_summary(job, session=None, timeout=10):
    """Best-effort fetch of the full JD for a thin-summary Workday job.
    Returns the job unchanged (never raises) if the fetch fails for any reason."""
    url = job.get("_wd_detail_url")
    if not url: return job
    if len(job.get("summary","")) > 200: return job  # already has real content
    try:
        s = session or requests
        r = s.get(url, timeout=timeout)
        if r.status_code != 200: return job
        info = r.json().get("jobPostingInfo") or {}
        desc = info.get("jobDescription") or ""
        # Html.unescape AFTER the tag strip: Workday returns
        # "&#43;", "&amp;", "&nbsp;" literally, which hid "7 + years" (Danaher).
        clean = html.unescape(re.sub("<[^>]+>", " ", desc)).strip()
        if clean: job["summary"] = clean[:4000]; job["_full"] = clean
        # Workday's CXS detail carries STRUCTURED remoteType
        # ("Remote" / "Hybrid" / "On-site") and postedOn ("Posted 17 Days Ago").
        # Both were discarded, so work model had to be guessed from JD text —
        # which failed on Cigna (remoteType=Hybrid, 5 yrs, scored 78 as a
        # "location unverified" neutral) and on Waystar (JD never says remote,
        # hybrid, on-site, OR Louisville, so text inference had nothing).
        # Fourth instance of the same bug class as is_remote / max_amount.
        # NOTE: some tenants put a JOB FAMILY in this field instead of a work
        # model — Waystar returns "Technology/Engineering". Only keep values
        # that actually name a work model, so a garbage value neither gates
        # nor prints as if the work model were verified.
        _rt = str(info.get("remoteType","") or "")
        if _rt and re.search(r"remote|hybrid|on-?site|in[-\s]?office|flex", _rt, re.I):
            job["remote_type"] = _rt
        if info.get("postedOn"):   job["posted_on"]   = str(info["postedOn"])
    except Exception:
        pass
    return job

# ── Board health check (--verify) ────────────────────────────────────────────
# Light one-request-per-board probe: proves each slug/tenant still resolves and
# reports raw posting counts (unfiltered). Run after editing ATS_BOARDS /
# WORKDAY_TARGETS, or periodically to catch boards that died or moved.
def _light_ats_check(slug, ats, s):
    try:
        if ats == "greenhouse":
            r = s.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=12)
            return ("live", len(r.json().get("jobs") or [])) if r.status_code == 200 else ("dead", 0)
        if ats == "lever":
            r = s.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode":"json"}, timeout=12)
            if r.status_code != 200: return "dead", 0
            d = r.json()
            return ("live", len(d)) if isinstance(d, list) else ("dead", 0)
        if ats == "ashby":
            r = s.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=12)
            return ("live", len(r.json().get("jobs") or [])) if r.status_code == 200 else ("dead", 0)
        if ats == "smartrecruiters":
            # SR answers 200 + totalFound:0 for ANY slug (even garbage), so an
            # empty board is UNVERIFIABLE (?) rather than confirmed live.
            r = s.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                      params={"limit":1}, timeout=12)
            if r.status_code != 200: return "dead", 0
            n = int(r.json().get("totalFound") or 0)
            return ("live", n) if n > 0 else ("unknown", 0)
        if ats == "rippling":
            r = s.get(f"https://ats.rippling.com/api/v2/board/{slug}/jobs",
                      params={"page":0,"pageSize":1}, timeout=12)
            if r.status_code != 200: return "dead", 0
            n = int(r.json().get("totalItems") or 0)
            return ("live", n) if n > 0 else ("unknown", 0)
        if ats == "jobvite":
            r = s.get(f"https://jobs.jobvite.com/{slug}/jobs", timeout=12)
            if r.status_code != 200: return "dead", 0
            n = len(re.findall(r'<td class="jv-job-list-name">', r.text))
            return ("live", n) if n > 0 else ("unknown", 0)
    except Exception:
        return "error", 0
    return "error", 0

def verify_boards():
    print(f"\n🔎 Verifying {len(ATS_BOARDS)} ATS boards + {len(WORKDAY_TARGETS)} Workday targets...\n")
    for name, lst in (("ATS_BOARDS", ATS_BOARDS), ("WORKDAY_TARGETS", WORKDAY_TARGETS)):
        dupes = {x for x in lst if lst.count(x) > 1}
        if dupes: print(f"  ⚠️  duplicate {name} entries: {sorted(dupes)}")
    dead, unknown, errors = [], [], []
    def _ats(board):
        slug, ats = board
        state, n = _light_ats_check(slug, ats, _retry_session())
        return slug, ats, state, n
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for slug, ats, state, n in ex.map(_ats, ATS_BOARDS):
            mark = {"live":"✓","dead":"✗","unknown":"?","error":"!"}[state]
            if state == "dead": dead.append(f"{slug} ({ats})")
            elif state == "unknown": unknown.append(f"{slug} ({ats})")
            elif state == "error": errors.append(f"{slug} ({ats})")
            print(f"  {mark} {slug:22} {ats:15} postings={n}")
    def _wd(target):
        tenant, dc, site = target
        try:
            r = _retry_session().post(
                f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                json={"appliedFacets":{},"limit":1,"offset":0,"searchText":""}, timeout=12)
            if r.status_code == 200 and isinstance(r.json().get("jobPostings"), list):
                return tenant, dc, site, "live", int(r.json().get("total") or 0)
        except Exception: pass
        return tenant, dc, site, "dead", 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for tenant, dc, site, state, n in ex.map(_wd, WORKDAY_TARGETS):
            mark = "✓" if state == "live" else "✗"
            if state == "dead": dead.append(f"{tenant} ({dc}/{site})")
            print(f"  {mark} {tenant:22} {dc:6} {site:28} postings={n}")
    total = len(ATS_BOARDS) + len(WORKDAY_TARGETS)
    live = total - len(dead) - len(unknown) - len(errors)
    print(f"\n  Summary: {total} checked | {live} live | {len(dead)} dead | "
          f"{len(unknown)} unverifiable (SR empty) | {len(errors)} transient errors")
    if dead:    print("  ✗ dead: " + ", ".join(dead))
    if unknown: print("  ? unverifiable: " + ", ".join(unknown))
    if errors:  print("  ! errors (re-run to confirm): " + ", ".join(errors))

def run(fresh=False, noscore=False):
    print(f"\n{'='*60}\n  🎯  Job Sweep — {datetime.now().strftime('%a %b %d %Y %I:%M %p')}\n{'='*60}\n")
    seen = set() if fresh else load_seen()
    if fresh: print("  --fresh: ignoring seen_jobs cache\n")
    print("📡 Fetching JobSpy (Indeed/ZipRecruiter/Glassdoor/LinkedIn)...")
    all_jobs = fetch_jobspy()
    print(f"   → {len(all_jobs)} raw\n🎲 Fetching Dice...")
    dice = fetch_dice(); print(f"   → {len(dice)} raw")
    bic = []  # Built In Colorado removed; see note above fetch_dice().
    print("🛰️  Fetching direct ATS boards (Greenhouse/Lever/Ashby/SmartRecruiters)...")
    ats = fetch_ats(); print(f"   → {len(ats)} raw")
    print("🏢 Fetching Workday enterprises...")
    wd = fetch_workday(); print(f"   → {len(wd)} raw")
    all_jobs += dice + bic + ats + wd
    print(f"\n📦 Total: {len(all_jobs)} | ", end="")
    new_jobs = []
    for job in all_jobs:
        # Hash the STABLE identity, not the display URL. Workday
        # rows carry _dedup_url (the pre-fix host+externalPath string) so the
        # URL correction above does not invalidate ~9k cached IDs.
        jid = make_id(job["title"], job["company"],
                      job.get("_dedup_url") or job["url"])
        if jid not in seen: seen.add(jid); new_jobs.append(job)
    print(f"🆕 New: {len(new_jobs)}")
    save_seen(seen)
    global DEAD_URLS_CACHE
    DEAD_URLS_CACHE = load_dead_urls()
    applied_companies = load_applied_companies()
    if applied_companies:
        print(f"  📋 Loaded {len(applied_companies)} already-applied companies from tracker\n")
    passed_companies = load_passed_companies()
    role_passed_companies = load_role_passed_companies()
    if passed_companies or role_passed_companies:
        print(f"  🚫 Loaded {len(passed_companies)} employer-level + "
              f"{len(role_passed_companies)} role-only previously-passed company keys from tracker\n")
    use_claude = (not noscore and ANTHROPIC_AVAILABLE and bool(ANTHROPIC_API_KEY)
                  and AI_SCORING_ENABLED)
    if noscore: print("  --noscore: keyword only")
    elif not AI_SCORING_ENABLED:
        # Say this LOUDLY. The danger of a degraded run is not
        # that it fails, it is that the report looks identical to a full one
        # and gets trusted the same way.
        print(f"\n{'!'*64}")
        print(f"  ⏸  AI SCORING PAUSED until {AI_PAUSED_UNTIL} (API budget). "
              f"KEYWORD-ONLY RUN.")
        print(f"  Match floor temporarily lowered {_MIN_SCORE_AI_ON} → {MIN_SCORE} to "
              f"compensate.")
        print(f"  Still fully active: every preflight gate (clearance, non-US, govt,")
        print(f"  staffing, salary floor, stale, physical-security) and the whole")
        print(f"  decision layer (work model, state eligibility, shift work, OT/ICS).")
        print(f"  NOT running: depth calibration, required-tooling gaps, company")
        print(f"  quality. VERIFY CONTENT FIT YOURSELF before building anything.")
        print(f"{'!'*64}\n")
    elif not use_claude: print("  ⚠️  No API key — keyword only")
    print(f"\n🔍 Scoring {len(new_jobs)} new jobs...\n")
    matches = []
    near_misses = []
    enrich_session = requests.Session()

    # Threading pass. ai_score() and enrich_thin_summary() were
    # both being called one-at-a-time in a plain for-loop — every job paid for
    # a full network round-trip serially, which is what actually made sweeps
    # slow (the fetch stages above were already threaded at 8-12 workers; this
    # loop was the unthreaded bottleneck). Split into: (1) cheap local
    # preflight+keyword pass, sequential; (2) gray-zone JD enrichment,
    # threaded, same ENRICH_CAP ceiling as before; (3) AI scoring, threaded;
    # (4) final classification, sequential, in original job order so report
    # ordering/behavior is unchanged. ai_score() builds its own Anthropic
    # client per call, so it's safe to run concurrently.
    SCORE_WORKERS = 8   # tune down if hitting Anthropic rate limits
    ENRICH_WORKERS = 8

    # Resolve collapsed Workday "N Locations" strings BEFORE
    # preflight, so non-US / location rules act on real geography.
    try:
        resolve_wd_locations(new_jobs, session=requests.Session())
    except Exception as e:
        print(f"  \u26a0\ufe0f  Workday location resolution skipped: {e}")

    # (1) local, sequential — no network calls, so no benefit from threading
    candidates = []
    for job in new_jobs:
        _rej = preflight_reason(job)
        if _rej:
            PREFLIGHT_REJECTS.setdefault(_rej, []).append(
                f"{job.get('title','?')[:52]} — {job.get('company','?')[:26]}"
                f"{'  |  ' + job['location'][:22] if job.get('location') else ''}")
            continue
        ks, kr = kw_score(job["title"], job.get("summary",""), job.get("location",""), job.get("company",""),
                          job.get("posted_on") or job.get("date_posted",""))
        # Was `if ks < 55: continue`, a hard pre-filter that starved
        # the AI stage. Sources with no description (Rippling/Jobvite/
        # SmartRecruiters) cap out around 53 on title+location alone with no
        # TIER1/TIER2 text to draw on, so they never got a chance at AI scoring.
        # Lowered to 35 so a clean title match alone is enough to reach Claude.
        if ks < 35: continue
        # Known applied/passed companies still get keyword-scored
        # and still appear in the report (tagged _dup_risk/_passed_risk below,
        # same as before — never silently dropped), but they no longer burn an
        # AI call: the company is already known, so an AI opinion on role fit
        # doesn't change what happens to the job, it just costs credits.
        skip_ai = (_co_hit(job.get("company",""), applied_companies)
                   or _co_hit(job.get("company",""), passed_companies)
                   or _role_pass_status(job, role_passed_companies) == "same")
        candidates.append({"job": job, "ks": ks, "kr": kr, "skip_ai": skip_ai})

    # (2) gray-zone JD enrichment — threaded, capped at ENRICH_CAP same as before.
    # A Workday job whose keyword score falls in the gray zone
    # (title-matched but ambiguous on location/content) gets one real JD fetch
    # instead of another guess. Slicing to ENRICH_CAP after filtering preserves
    # the original "first N eligible, in sweep order" semantics.
    enrich_pool = [c for c in candidates
                   if c["job"].get("_wd_detail_url")
                   and ENRICH_GRAY_LO <= c["ks"] <= ENRICH_GRAY_HI][:ENRICH_CAP]

    def _enrich_one(item):
        job = enrich_thin_summary(item["job"], session=enrich_session)
        item["job"] = job
        if len(job.get("summary","")) > 200:
            ks2, kr2 = kw_score(job["title"], job["summary"],
                                 job.get("location",""), job.get("company",""),
                                 job.get("posted_on") or job.get("date_posted",""))
            # Surface the before/after so a match's report line
            # actually shows the enrichment fired.
            print(f"   📄 JD-enriched: {job['title']} @ {job.get('company','')} "
                  f"— kw_score {item['ks']}→{ks2}")
            item["ks"], item["kr"] = ks2, kr2 + ["JD-enriched"]
        # RE-RUN PREFLIGHT AFTER ENRICHMENT. Ordering gap found
        # while shipping the clearance scan: preflight runs at step (2) on
        # whatever text the source gave us, and enrichment does not happen
        # until step (2b). A thin/empty-summary Workday posting therefore got
        # its ONLY preflight check against text that did not exist yet, and the
        # full JD fetched moments later was never re-screened. That is exactly
        # the population where a clearance, public-trust or government
        # disqualifier first becomes visible. Re-screening here is free (the
        # text is already in hand) and the reason string is tagged so the
        # reject dump shows which drops came from enriched text.
        # Dice cards lie about age (see _dice_true_posted_date).
        # Replace the card's "Today" with the detail page's real datePosted
        # BEFORE re-running preflight, so a bumped stale req drops here.
        if str(job.get("source","")).lower().startswith("dice"):
            _true = _dice_true_posted_date(job.get("url",""), enrich_session)
            if _true and _true != str(job.get("posted_on","")):
                print(f"   🗓  Dice true date: {job.get('title','?')[:44]} — "
                      f"card said {job.get('posted_on','?')}, actually {_true}")
                job["posted_on"] = _true
                job["_dice_date_corrected"] = True
        _rej2 = preflight_reason(job)
        if _rej2:
            item["_post_enrich_reject"] = _rej2
            PREFLIGHT_REJECTS.setdefault(f"{_rej2} (after JD enrichment)", []).append(
                f"{job.get('title','?')[:52]} — {job.get('company','?')[:26]}"
                f"{'  |  ' + job['location'][:22] if job.get('location') else ''}")
        return item

    if enrich_pool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=ENRICH_WORKERS) as ex:
            list(ex.map(_enrich_one, enrich_pool))
        _before = len(candidates)
        candidates = [c for c in candidates if not c.get("_post_enrich_reject")]
        if _before != len(candidates):
            print(f"   🚫 Dropped {_before - len(candidates)} posting(s) at re-preflight "
                  f"once the full JD was in hand\n")

    # (3) AI scoring — threaded, skips jobs at already-applied/passed companies
    def _score_one(item):
        if use_claude and not item["skip_ai"]:
            cs, cr = ai_score(item["job"]["title"], item["job"].get("company",""),
                               item["job"].get("summary",""), item["job"].get("location",""),
                               item["job"].get("salary",""),
                               co_gov=_colorado_govt(item["job"]))
            item["cs"], item["cr"] = cs, cr
        return item

    to_score = [c for c in candidates if not c["skip_ai"]] if use_claude else []
    skipped_known = len(candidates) - len(to_score) if use_claude else 0
    if to_score:
        with concurrent.futures.ThreadPoolExecutor(max_workers=SCORE_WORKERS) as ex:
            list(ex.map(_score_one, to_score))
    if skipped_known:
        print(f"  💰 Skipped AI scoring for {skipped_known} job(s) at already-applied/passed companies\n")

    # (4) final classification — sequential, preserves original job order
    for item in candidates:
        job, ks, kr = item["job"], item["ks"], item["kr"]
        cs, cr = None, ""          # explicit per-iteration reset; previously
                                   # these leaked across loop iterations when use_claude
                                   # was on and an item had no cs/cr recorded.
        if use_claude:
            cs, cr = item.get("cs"), item.get("cr")
            # Was a full override (fs = cs), which let one harsh AI
            # verdict erase a strong keyword/title match, especially unfair to
            # jobs with thin descriptions the AI has little to go on. Now takes
            # whichever signal is more confident.
            # Max() was the single biggest scoring defect. It let a
            # strong keyword/title match completely erase a HARD AI penalty:
            # Spire (clearance), Paragon (federal set-aside), FIS (Brazil) and
            # Convera (AML) were all correctly flagged by the AI and then
            # overridden back up to 51-78 by title keywords. A very low AI score
            # now means the AI found a disqualifier, and is respected as a veto;
            # above that band max() still protects thin-description postings.
            # Guardrail. A bare low score is not enough to veto:
            # if Haiku is simply miscalibrated on a thin description, max()
            # should still rescue the posting. The veto now requires the AI to
            # have NAMED a hard-exclusion reason, so it fires on real
            # disqualifiers and not on noise.
            _flag_re = AI_HARD_FLAG_NONGOV_RE if _colorado_govt(job) else AI_HARD_FLAG_RE  # 
            if cs is not None and cs <= 25 and _flag_re.search(cr or ""):
                fs, fr = cs, [f"🤖 VETO {cr}"] + kr
            elif cs is None:
                fs, fr = ks, kr
            elif cs >= ks:
                # PROMOTION REMOVED (policy). The AI may now only
                # ever LOWER a score; it can never raise one. Rationale: every
                # documented Haiku fabrication ran in the promotion direction, so
                # the AI_MAX_PENALTY guardrail was pointed the wrong way. Cleerly
                # led its run at 82 on an "excellent FedRAMP skills match" against
                # a JD containing no FedRAMP; the same run credited Drata
                # familiarity the user does not have; Ampcus scored 78 with a rationale
                # that identified the employer as a staffing firm; Home Depot got
                # an invented "Austin, TX on-site/hybrid"; Constellation West got
                # "no clearance flags detected" while requiring an active Secret.
                # Depth calibration — the one thing the model is genuinely good at
                # (appsec / detection-as-code / SOAR vs GRC+VM) — is a PENALTY and
                # survives untouched below. The rationale still prints, so a real
                # promotion argument is visible for the user to act on by hand.
                fs, fr = ks, [f"🤖 {cr}"] + kr          # held at keyword score
            elif AI_THIN_DESC_RE.search(cr or ""):
                fs, fr = ks, [f"🤖 {cr}"] + kr          # thin desc: old max() shield
            else:
                fs = max(cs, ks - AI_MAX_PENALTY)   # capped downward adjustment
                fr = [f"🤖 {cr}"] + kr
                if fs < ks: fr = fr + [f"ai-penalty {fs - ks}"]
        else:
            fs, fr = ks, kr
        # Ghost signature was tagged but not scored, so Discord,
        # TalentAlly and Paragon (all blank-location/blank-salary/thin-desc)
        # ranked at 72-78 alongside verified postings. Penalize so unverifiable
        # listings sort below real ones instead of leading the report.
        _gr = _ghost_risk(job)
        if _gr:
            fs = max(0, fs - 15); fr = fr + ["ghost-signature -15"]
        # AI RATIONALE / AI SCORE DISAGREEMENT. The veto above only
        # reads the rationale when cs <= 25, so a posting could score 89-95 while
        # its OWN rationale named a hard exclusion and still lead the match list.
        # Five such postings in one run: Core Specialty 95 ("tooling gap is
        # disqualifying"), Unio Digital 95 ("geographic constraint is a hard
        # disqualifier"), Insurance Office of America 89 ("Hard exclusion:
        # location"), McHenry IL GRC 89 ("location disqualifies"), IO Datasphere
        # 71 ("Hard location exclusion"). A NAMED disqualifier is now honored at
        # ANY score, not just a low one.
        # Capped, not vetoed, deliberately: the model is sometimes wrong about
        # what is "hard" (it has called Denver-eligible remote roles geographic
        # exclusions), so these belong in near-misses under the user's eye rather
        # than deleted — same reasoning as the location and salary-floor caps.
        if fs >= MIN_SCORE and cs is not None and _ai_names_disqualifier(cr):
            fs = MIN_SCORE - 1
            fr = fr + ["🤖 AI named a hard disqualifier in its own rationale — capped"]

        # Non-Denver + work model unstated: cap into the near-miss
        # band rather than dropping, so it still gets a human glance.
        if fs >= MIN_SCORE and _wd_enumerated_states_exclude_colorado(job):
            fs = MIN_SCORE - 1
            _n = len(job.get("_wd_all_locations") or [])
            fr = fr + [f"remote req enumerates {_n} eligible states and Colorado is NOT among them — capped"]
        # Defense-industrial-base signal (CMMC/DFARS): cap, never drop.
        if fs >= MIN_SCORE and _dib_signal(job):
            fs = MIN_SCORE - 1
            fr = fr + [f"JD names {_dib_signal(job).upper()} (DoD supply-chain compliance) — "
                       f"defense-adjacent, capped; your call against the defense-contractor exclusion"]
        # Top-of-band just under the floor: cap, never drop.
        if fs >= MIN_SCORE and job.get("_salary_near_floor") is not None:
            fs = MIN_SCORE - 1
            _t = job["_salary_near_floor"]
            fr = fr + [f"top of band ${_t:,.0f} is "
                       f"{(1 - _t / MIN_SALARY) * 100:.0f}% under the ${MIN_SALARY:,.0f} "
                       f"floor — capped, not dropped; your call"]
        if fs >= MIN_SCORE and _needs_location_cap(job):
            fs = MIN_SCORE - 1
            # A blank location would render as "non-Denver ()",
            # which reads like a parse bug rather than the real finding.
            _cap_loc = (job.get("location") or "").strip()
            fr = fr + ([f"non-Denver ({_cap_loc}), work model unstated — capped"]
                       if _cap_loc else
                       ["location field is EMPTY — geography unknown, work model unstated — capped"])
        # A rescued senior must never look like an ordinary
        # analyst-band row. Name the evidence that bought it the exemption.
        if job.get("_senior_rescue_years") is not None:
            fr = fr + [f"\u26a0\ufe0f SENIOR title kept — JD states "
                       f"{job['_senior_rescue_years']}-{job['_senior_rescue_ceiling']} yrs "
                       f"(floor <= {SENIOR_RESCUE_MAX_FLOOR}) — verify the band before applying"]
        if fs >= MIN_SCORE:
            job["score"] = fs; job["reasons"] = fr
            # Tag, don't drop. A company-level match against the
            # tracker could still be a genuinely different req at that company,
            # and a ghost-signature company could still be a real small
            # employer — both get flagged for a human check, never silently
            # filtered.
            job["_dup_risk"] = _co_hit(job.get("company",""), applied_companies)
            _rps = _role_pass_status(job, role_passed_companies)
            job["_passed_risk"] = (_co_hit(job.get("company",""), passed_companies)
                                   or _rps == "same")
            job["_passed_role_risk"] = (not job["_passed_risk"]) and _rps == "other"
            job["_ghost_risk"] = _gr
            matches.append(job)
        elif fs >= 40:
            job["score"] = fs; job["reasons"] = fr; near_misses.append(job)
    if enrich_pool:
        print(f"  📄 JD-enriched {len(enrich_pool)} gray-zone Workday posting(s) before final scoring\n")
    matches.sort(key=lambda x: x["score"], reverse=True)

    # WITHIN-RUN DUPLICATE COLLAPSE. Existing duplicate detection
    # only compared against the tracker, never employer+title inside the current
    # result set. In one run three employers took roughly a third of the match
    # slots (4, 3 and 2 of 29); in another, one employer held 7 of 17.
    # Collapse on (normalized company, normalized title): keep the
    # highest-scoring row, fold the rest in as alternate source links so no
    # posting URL is lost. Matches are already score-sorted, so the first row
    # seen for a key is the keeper. Deliberately NOT keyed on location — the
    # same req syndicated to Atlanta/Raleigh/"3 Locations" is the duplicate we
    # are collapsing, not three separate jobs.
    # Now delegates to the module-level _role_key() so the
    # within-run collapse and the cross-run recurrence check cannot drift.
    _collapsed, _folded = _collapse_duplicate_matches(matches)
    matches = _collapsed

    # CROSS-RUN RECURRENCE. Annotate any match this role key has
    # already surfaced under within SURFACED_WINDOW_DAYS at a DIFFERENT url,
    # then record today's matches AND near-misses for future runs. Near-misses
    # are recorded too because a role often lands 72 in one metro and 68 in
    # another (VulnCheck did exactly that), and the pattern is only visible if
    # both bands are remembered. Annotation only - nothing is dropped or
    # rescored, so this cannot change any verdict.
    _surf = load_surfaced()
    _today = datetime.now().date()
    for _j in matches:
        _prev = _surf.get(_role_key(_j), [])
        _hits = []
        for _e in _prev:
            if _e.get("u") == _j.get("url"):
                continue
            try:
                _d = datetime.strptime(_e.get("d", ""), "%Y-%m-%d").date()
            except Exception:
                continue
            if (_today - _d).days <= SURFACED_WINDOW_DAYS:
                _hits.append(_e)
        if _hits:
            _j["_prior_surfaced"] = _hits
    for _j in list(matches) + list(near_misses):
        _k = _role_key(_j)
        _lst = _surf.setdefault(_k, [])
        if not any(_e.get("u") == _j.get("url") for _e in _lst):
            _lst.append({"d": _today.strftime("%Y-%m-%d"),
                         "loc": _j.get("location", ""),
                         "u": _j.get("url", ""),
                         "s": _j.get("score", "")})
    for _k in list(_surf):
        _keep = []
        for _e in _surf[_k]:
            try:
                _d = datetime.strptime(_e.get("d", ""), "%Y-%m-%d").date()
            except Exception:
                continue
            if (_today - _d).days <= SURFACED_RETENTION_DAYS:
                _keep.append(_e)
        if _keep:
            _surf[_k] = _keep
        else:
            del _surf[_k]
    save_surfaced(_surf)

    # NEAR-MISS COLLAPSE. The within-run collapse was
    # applied to `matches` ONLY, so the near-miss band stayed padded with
    # metro-syndicated copies of one req: Insurance Office of America put 8
    # identical Florida rows in a single band at 51 each, and Deloitte's
    # "Cyber Consultant ASM Vulnerability Management" has 13 across the corpus.
    # The printed near-miss COUNT was therefore not a count of distinct roles,
    # which is the number a reader actually scans against. Same key, same
    # keep-highest rule, same fold-in of alternate links.
    # ORDER MATTERS: this runs AFTER the cross-run recorder above, so every
    # syndicated copy is still recorded in surfaced_roles.json - the folded
    # rows ARE the per-metro evidence and must not be lost.
    near_misses.sort(key=lambda x: x["score"], reverse=True)
    # CRASH FIX. The first-party-keeper refactor replaced
    # the match collapse with _collapse_duplicate_matches() and deleted the
    # `_dup_key = _role_key` alias, but this near-miss block still called
    # _dup_key -> NameError at the end of every run (two runs died here AFTER
    # fetching, so their rows were cached as seen and lost).
    # Uses the same helper as matches, so the first-party-beats-aggregator
    # rule now also applies to near-misses — which is where the motivating
    # case actually landed (a location-capped row is a near-miss).
    near_misses, _nm_folded = _collapse_duplicate_matches(near_misses)

    # ══════════════════════════════════════════════════════════════════
    # DECISION LAYER.  See sweep_decide.py for the rationale.
    # Everything below this point in the report used to be a manual job: read
    # each match, read each capped near-miss, and decide. Three runs went
    # 4/1/5 matches to ZERO applications doing exactly that by hand.
    #
    # THE POOL IS MATCHES *PLUS CAPPED NEAR-MISSES*, deliberately. A capped row
    # is one that scored >= MIN_SCORE and was pushed to MIN_SCORE-1 by a rule
    # that means "a human should look" — which is precisely the population this
    # layer exists to resolve. one run had five target-title rows sitting
    # there and read to the user as an empty market.
    # ══════════════════════════════════════════════════════════════════
    _decide_ctx = {"is_denver_metro": _is_denver_metro,
                   "is_metro_borderline": _is_metro_borderline,
                   "posting_age_days": _posting_age_days,
                   "min_salary": MIN_SALARY,
                   # The decision layer is 100% deterministic and
                   # unaffected by the API pause, but a row it clears has NOT
                   # had its content fit judged when this is False. Say so on
                   # the row itself, not only in the console banner, because the
                   # written file outlives the terminal scrollback.
                   "ai_scored": use_claude}
    _capped_re = re.compile(r"— capped$")
    _capped_nm = [j for j in near_misses
                  if any(_capped_re.search(str(r)) for r in (j.get("reasons") or []))]
    _pool = list(matches) + _capped_nm
    _apply, _review, _passed = [], [], []
    for _j in _pool:
        try:
            _v, _why = sweep_decide.decide(_j, _decide_ctx)
        except Exception as _e:
            # A decision-layer bug must never swallow a lead. Fail to REVIEW.
            _v, _why = sweep_decide.REVIEW, [f"decision layer errored ({_e}) — read this one manually"]
        _j["_verdict"], _j["_verdict_why"] = _v, _why
        ({sweep_decide.APPLY: _apply,
          sweep_decide.REVIEW: _review}.get(_v, _passed)).append(_j)

    print(f"{'='*60}\n  \U0001f3af  VERDICT — {len(_apply)} APPLY · {len(_review)} REVIEW · "
          f"{len(_passed)} auto-passed  (from {len(_pool)} scored rows)\n{'='*60}\n")

    def _print_verdict(job, mark):
        print(f"  {mark}  [{job.get('score','?')}/100]  {job['title']}")
        print(f"        {job['company']}  |  {job.get('location','') or 'location not stated'}"
              f"  |  {job.get('source','')}")
        if _has_salary(job): print(f"        \U0001f4b0 {job['salary']}")
        print(f"        {job.get('url','')}")
        for _r in job.get("_verdict_why", []):
            print(f"        · {_r}")
        for _cl in _contract_display_lines(job):   # 
            print(f"        {_cl}")
        for _src, _loc, _u in (job.get("_alt_urls") or []):
            print(f"        \U0001f501 also posted: {_src or '?'}"
                  f"{(' | ' + _loc) if _loc else ''} — {_u}")
        print()

    if _apply:
        print(f"  ✅ APPLY ({len(_apply)}) — nothing blocking; tailor and send:\n")
        for _j in sorted(_apply, key=lambda x: -x.get("score", 0)):
            _print_verdict(_j, "✅ APPLY")
    if _review:
        print(f"  ❓ REVIEW ({len(_review)}) — one material fact could not be settled "
              f"from the posting text:\n")
        for _j in sorted(_review, key=lambda x: -x.get("score", 0)):
            _print_verdict(_j, "❓ REVIEW")
    if not _apply and not _review:
        print("  Nothing to act on this sweep. The auto-passed list below is the "
              "audit trail — scan it for anything that should NOT be there.\n")
    if _passed:
        print(f"  \U0001f6ab AUTO-PASSED ({len(_passed)}) — decided by rule, listed so an "
              f"over-eager rule stays visible:\n")
        for _j in sorted(_passed, key=lambda x: -x.get("score", 0)):
            print(f"     [{_j.get('score','?')}]  {_j['title']}  —  {_j['company']}"
                  f"  |  {_j.get('location','') or 'no location'}")
            for _r in _j.get("_verdict_why", []):
                print(f"           · {_r}")
        print()

    # Written, not just printed: a console-only decision has to be re-derived
    # the next time the terminal opens. DECISIONS_LATEST.md is a stable path
    # to just open; the timestamped JSON is the audit trail.
    try:
        _dec_dir = os.path.join(os.path.dirname(__file__), "files")
        os.makedirs(_dec_dir, exist_ok=True)
        _stamp = datetime.now().strftime("%Y%m%d_%H%M")
        _fields = ("score","title","company","location","url","source","salary",
                   "salary_max","reasons","_verdict","_verdict_why")
        with open(os.path.join(_dec_dir, f"decisions_{_stamp}.json"), "w") as _f:
            json.dump([{k: v for k, v in j.items() if k in _fields} for j in _pool],
                      _f, indent=2)
        _md = [f"# Sweep decisions — {datetime.now().strftime('%a %b %d %Y %I:%M %p')}",
               "",
               f"**{len(_apply)} APPLY · {len(_review)} REVIEW · {len(_passed)} auto-passed** "
               f"out of {len(_pool)} scored rows.", ""]
        if not use_claude:
            _md += ["> ⏸ **KEYWORD-ONLY RUN — AI scoring paused"
                    + (f" until {AI_PAUSED_UNTIL}" if not AI_SCORING_ENABLED else "")
                    + f"** (match floor {MIN_SCORE}, normally {_MIN_SCORE_AI_ON}).",
                    "> Every preflight gate and the entire decision layer ran normally — "
                    "clearance, non-US, govt, staffing, salary floor, freshness, "
                    "physical-security, work model, state eligibility, shift work, OT/ICS.",
                    "> **Not run:** depth calibration, required-tooling gaps, company "
                    "quality. A row below can be clean on every wrapper rule and still be "
                    "the wrong job — check content fit before building anything.", ""]
        for _label, _bucket in (("✅ APPLY", _apply), ("❓ REVIEW", _review),
                                ("🚫 AUTO-PASSED", _passed)):
            if not _bucket: continue
            _md += [f"## {_label} ({len(_bucket)})", ""]
            for _j in sorted(_bucket, key=lambda x: -x.get("score", 0)):
                _md.append(f"### [{_j.get('score','?')}/100] {_j['title']} — {_j['company']}")
                _md.append(f"{_j.get('location','') or 'location not stated'} · "
                           f"{_j.get('source','')}"
                           + (f" · {_j['salary']}" if _j.get("salary") else ""))
                _md.append("")
                _md.append(f"<{_j.get('url','')}>")
                _md.append("")
                for _r in _j.get("_verdict_why", []):
                    _md.append(f"- {_r}")
                _md.append("")
        with open(os.path.join(_dec_dir, "DECISIONS_LATEST.md"), "w") as _f:
            _f.write("\n".join(_md))
        print(f"  \U0001f4c4 Decisions written to files/DECISIONS_LATEST.md "
              f"(and decisions_{_stamp}.json)\n")
    except Exception as _e:
        print(f"  ⚠️  Could not write decision files: {_e}\n")

    print(f"{'='*60}\n  ✅  {len(matches)} matches (≥{MIN_SCORE}/100)\n{'='*60}\n")
    if _folded:
        print(f"  🔁 Collapsed {_folded} duplicate posting(s) of the same role "
              f"into their highest-scoring row (alternate links shown inline).\n")
    if not matches:
        print("  Nothing new above threshold this sweep.")
    else:
        for job in matches:
            s = job["score"]
            badge = "🔥 STRONG" if s >= 75 else "✅ GOOD"
            print(f"  {badge}  [{s}/100]  {job['title']}")
            print(f"           {job['company']}  |  {job.get('location','')}  |  {job['source']}")
            if _has_salary(job): print(f"           💰 {job['salary']}")
            # Show work model + age on every match so a hybrid or
            # long-open req is obvious at a glance instead of needing a click.
            _rt = job.get("remote_type","")
            _ag = _posting_age_days(job.get("posted_on") or job.get("date_posted",""))
            _bits = []
            if _rt: _bits.append(f"🏢 {_rt}")
            if _ag is not None: _bits.append(f"🗓 {_ag}d old")
            if _bits: print("           " + "  |  ".join(_bits))
            print(f"           {job.get('url','')}")
            if job['reasons']: print(f"           {job['reasons'][0]}")
            for _cl in _contract_display_lines(job):   # 
                print(f"           {_cl}")
            # Both flags print unconditionally alongside the AI
            # reason line (which only ever shows reasons[0]) so they can't go
            # silently unseen the way JD-enriched did before the visibility fix.
            if job.get("_dup_risk"):
                print(f"           ⚠️  POSSIBLE DUPLICATE — {job['company']} appears already "
                      f"applied-to in the tracker; verify this is a different req before applying")
            if job.get("_passed_risk"):
                print(f"           🚫 PREVIOUSLY PASSED — {job['company']} has a confirmed "
                      f"false-positive/rejected match in the tracker; verify this is a genuinely "
                      f"different req before treating it as a new lead")
            if job.get("_passed_role_risk"):
                print(f"           🔎 ROLE-LEVEL PASS ON FILE — a different {job['company']} req "
                      f"was passed (company itself not excluded); read this one on its merits")
            # Undated postings pass the freshness filter because their
            # source publishes no date, not because they are fresh. Name the source
            # so the coverage gap stays visible.
            if _posting_age_days(job.get("posted_on") or job.get("date_posted","")) is None:
                print(f"           \U0001f4c5 NO POSTING DATE from {job.get('source','?')} — "
                      f"age unknown — judge staleness yourself from the posting itself")
                # When LinkedIn handed us the external apply URL,
                # print it: it is the first-party posting, which is where a real
                # date (and often a salary band) actually lives. Verification
                # aid only - the sweep does not refetch it yet.
                _au = job.get("apply_url","")
                _ats = _classify_ats_url(_au)
                if _au and _ats:
                    print(f"           \U0001f517 RESOLVED APPLY URL ({_ats}) — check the "
                          f"date here: {_au}")
                elif _au:
                    print(f"           \U0001f517 RESOLVED APPLY URL (unrecognized ATS) — {_au}")
            if job.get("_ghost_risk"):
                print(f"           👻 GHOST-RISK — unknown company, no location/salary, thin "
                      f"description; verify legitimacy before spending any resume time")
            # Same role, earlier run, different posting id.
            if job.get("_prior_surfaced"):
                _ps = job["_prior_surfaced"]
                _where = "; ".join(
                    f"{(e.get('loc') or 'location unstated')} on {e.get('d')}"
                    + (f" at {e.get('s')}" if e.get("s") != "" else "")
                    for e in _ps[:3])
                print(f"           \U0001f501 SEEN BEFORE — this company+title already "
                      f"surfaced {len(_ps)}x under a different posting id: {_where}"
                      + (" …" if len(_ps) > 3 else "")
                      + ". Likely one req syndicated per metro; confirm state "
                        "eligibility before spending resume time.")
            # Alternate postings of the SAME role folded in above.
            # Shown, not dropped: a syndicated copy sometimes carries a salary
            # band or a work model the winning row lacks.
            for _src, _loc, _u in (job.get("_alt_urls") or []):
                print(f"           🔁 also posted: {_src or '?'}"
                      f"{(' | ' + _loc) if _loc else ''} — {_u}")
            print()
    # MEASUREMENT STAGE for the LinkedIn->ATS refetch decision.
    # The open question is what fraction of UNDATED LinkedIn rows carry an apply
    # URL that resolves to a supported ATS — i.e. how much a per-job refetch
    # would actually buy. Print it every run; decide once there is a real number.
    _scored_all = list(matches) + list(near_misses)
    _li_undated = [j for j in _scored_all
                   if "linkedin" in str(j.get("source","")).lower()
                   and _posting_age_days(j.get("posted_on") or j.get("date_posted","")) is None]
    # MEASURED AND ANSWERED: 0/9 on the first live run,
    # and the cause is source-side, not a plumbing bug. Verified three ways:
    # job_url_direct IS in JobSpy's output schema (util.desired_order); a direct
    # probe with linkedin_fetch_description=True returned None for 6/6 rows; and
    # fetching LinkedIn's guest jobPosting endpoint directly shows the string
    # "applyUrl" appears NOWHERE in the page (offsite-apply indicator present,
    # URL absent). LinkedIn removed the external apply URL from unauthenticated
    # job pages, so job_url_direct will be empty for EVERY LinkedIn row.
    # The capture stays as a CANARY - it costs nothing and lights up if LinkedIn
    # restores the block - but a permanent "0/N" line every run is pure noise,
    # so print only when there is something to report.
    if _li_undated:
        _res = [(_classify_ats_url(j.get("apply_url","")), j) for j in _li_undated]
        _hit = [a for a, _ in _res if a]
        _raw = [j for a, j in _res if not a and j.get("apply_url")]
        _by = {}
        for a in _hit: _by[a] = _by.get(a, 0) + 1
    if _li_undated and (_hit or _raw):
        print(f"  🔗 LinkedIn->ATS resolution coverage: {len(_hit)}/{len(_li_undated)} "
              f"undated LinkedIn rows resolved to a known ATS"
              + (f" ({', '.join(f'{k} {v}' for k, v in sorted(_by.items()))})" if _by else "")
              + (f"; {len(_raw)} had an apply URL on an unrecognized host" if _raw else "")
              + ".")
        for _j in _raw[:5]:
            print(f"       unrecognized: {_j.get('apply_url','')[:110]}")
        print()

    # Surface near-misses (40-61) instead of a blank report, so a
    # 0-match sweep is still actionable rather than a total blackout.
    if near_misses:
        near_misses.sort(key=lambda x: x["score"], reverse=True)
        print(f"  📎 {len(near_misses)} near-misses (40-{MIN_SCORE-1}/100) — worth a manual glance:\n")
        if _nm_folded:
            print(f"     🔁 {_nm_folded} duplicate posting(s) of the same role collapsed "
                  f"into their highest-scoring row — this is a count of distinct ROLES.\n")
        # CAPPED-ROW VISIBILITY. One run read as "no
        # security analyst or GRC analyst roles found" when five target-title rows
        # (VeSync InfoSec Analyst, LPL Tech Governance x2, Weaver GRC Associate x2)
        # had scored >= MIN_SCORE and were pushed to exactly MIN_SCORE-1 by the
        # location cap. The caps are correct — they exist to force a human glance —
        # but the report gave no signal that the near-miss band held would-be
        # matches, so a capped run read as an empty market. Name the caps.
        _cap_re = re.compile(r"— capped$")
        _capped = [j for j in near_misses
                   if any(_cap_re.search(str(r)) for r in (j.get("reasons") or []))]
        if _capped:
            _why = {}
            for j in _capped:
                for r in (j.get("reasons") or []):
                    if _cap_re.search(str(r)):
                        _k = ("location/work-model"
                              if ("non-Denver" in str(r) or "EMPTY" in str(r))
                              else "state-eligibility" if "eligible states" in str(r)
                              else "AI-named disqualifier")
                        _why[_k] = _why.get(_k, 0) + 1
                        break
            _bits = ", ".join(f"{v} {k}" for k, v in sorted(_why.items()))
            print(f"     \u26a0\ufe0f  {len(_capped)} of these scored >= {MIN_SCORE} before a cap "
                  f"({_bits}) — near-misses by RULE, not by fit.\n")
        # This printed only near_misses[:10] while the header
        # reported the true count, so a "26 near-misses" run only ever showed
        # 10 and the rest were silently unrecoverable (confirmed missing from
        # a pasted-back run log). PREFLIGHT_REJECTS already
        # got a full JSON dump ; near-misses never did. Same fix:
        # console still shows the top NEAR_MISS_SHOW, but nothing is lost.
        for job in near_misses[:NEAR_MISS_SHOW]:
            print(f"     [{job['score']}]  {job['title']}  —  {job['company']}  |  {job.get('location','')}")
            print(f"           {job.get('url','')}")
            for _cl in _contract_display_lines(job):   # 
                print(f"           {_cl}")
        if len(near_misses) > NEAR_MISS_SHOW:
            print(f"     … {len(near_misses) - NEAR_MISS_SHOW} more — see full dump below")
        try:
            _nm_path = os.path.join(os.path.dirname(__file__), "files",
                                     f"near_misses_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
            # Added "salary", "salary_max" and "reasons" to the dump.
            # Before this the dump carried only title/company/location/score/source/url,
            # so it recorded THAT a role near-missed but never WHY. That made every
            # scoring-side loosening change unauditable after the fact: the only way to
            # find roles suppressed by an old scoring rule was a full --fresh re-score
            # through the API. With the rationale and band persisted, a future change
            # (comp thresholds, on-call, tooling penalties) can be checked against past
            # runs for free before deciding whether the --fresh spend is justified.
            with open(_nm_path, "w") as _f:
                json.dump([{k: v for k, v in j.items() if k in
                            ("score","title","company","location","url","source",
                             "salary","salary_max","reasons")}
                           for j in near_misses], _f, indent=2)
            print(f"  📄 Full near-miss list ({len(near_misses)} items) written to {_nm_path}\n")
        except Exception as _e:
            print(f"  ⚠️  Could not write near-miss dump: {_e}\n")
    # Print what preflight threw away. A clean match list proves
    # precision; only this proves recall. Scan it for anything that should NOT
    # be here — that is the signal a filter has gone too far.
    if PREFLIGHT_REJECTS:
        _tot = sum(len(v) for v in PREFLIGHT_REJECTS.values())
        _order = sorted(PREFLIGHT_REJECTS, key=lambda r: -len(PREFLIGHT_REJECTS[r]))
        # Full dump alongside the truncated console view, so the
        # complete reject list (not just REJECT_SHOW=6 samples per reason) can
        # be audited for false-negatives without rerunning the whole sweep.
        try:
            _dump_path = os.path.join(os.path.dirname(__file__), "files",
                                       f"preflight_rejects_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
            with open(_dump_path, "w") as _f:
                json.dump(PREFLIGHT_REJECTS, _f, indent=2)
            print(f"  📄 Full reject list ({_tot} items, all reasons) written to {_dump_path}\n")
        except Exception as _e:
            print(f"  ⚠️  Could not write full reject dump: {_e}\n")
        print(f"  🗑  DROPPED AT PREFLIGHT ({_tot}) — "
              f"{' · '.join(f'{r} {len(PREFLIGHT_REJECTS[r])}' for r in _order)}\n")
        for reason in _order:
            items = PREFLIGHT_REJECTS[reason]
            print(f"     {reason}  ({len(items)})")
            for it in items[:REJECT_SHOW]:
                print(f"        · {it}")
            if len(items) > REJECT_SHOW:
                print(f"        · … {len(items) - REJECT_SHOW} more")
            print()
    print(f"{'='*60}\n  Done — {datetime.now().strftime('%I:%M %p')}\n{'='*60}\n")

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--noscore", action="store_true")
    p.add_argument("--verify", action="store_true",
                   help="health-check every ATS/Workday board and exit (no sweep)")
    a = p.parse_args()
    if a.verify:
        verify_boards()
    else:
        run(fresh=a.fresh, noscore=a.noscore)
