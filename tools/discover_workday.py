#!/usr/bin/env python3
"""Workday board discovery across ALL data centers.

WHY THIS EXISTS
A first pass guessed tenant/site as wd1|wd5 + External|Careers and
produced a "no board found" list that was flatly wrong: Medtronic, Banner,
Intermountain and Sutter all "missed" that pattern while already sitting in
WORKDAY_TARGETS under other sites/DCs. A failed GUESS is not evidence of
absence.

THE DISCRIMINATOR
*.myworkdayjobs.com is a wildcard host: a plain GET returns 406 for every
tenant, real or fake, so host resolution proves nothing. The CXS POST error
codes DO discriminate:

  POST /wday/cxs/{tenant}/{GARBAGE_SITE}/jobs
    404 errorCode S21 "not found: Job_Posting_Site_ID"  -> tenant+DC are REAL
    403 errorCode S22 "permission denied"               -> tenant+DC are REAL
    422 HTTP_422                                        -> tenant absent here

STRATEGY
  Stage 1  9 probes with a sentinel site name pin tenant+DC (short-circuits).
  Stage 2  brute-force site names against the confirmed tenant+DC.
  Stage 3  scrape the careers page for the literal myworkdayjobs URL.

Stage 3 is the highest-value step and found five boards stages 1-2 could not:
External_Rockwell_Automation, applied (Flowserve), Resmed_External_Careers,
Graco_Careers (on wd501 - a DC missing from WORKDAY_DCS at the time), and
Wolfspeed under its legacy tenant name "cree".
"""
import concurrent.futures as cf
import json
import re
import sys
import urllib.error
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
      "Content-Type": "application/json", "Accept": "application/json"}
DCS = ["wd1", "wd3", "wd5", "wd10", "wd12", "wd101", "wd103", "wd105", "wd108", "wd501"]
SENTINEL = "ZzGarbageSite404Probe"


def probe(tenant, dc, site, timeout=15):
    """Return (http_status, total_or_errorCode). status 200 => real public board."""
    url = f"https://{tenant}.{dc}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    body = json.dumps({"appliedFacets": {}, "limit": 1, "offset": 0,
                       "searchText": ""}).encode()
    req = urllib.request.Request(url, data=body, headers=UA, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200, json.loads(r.read()).get("total")
    except urllib.error.HTTPError as e:
        try:
            code = json.loads(e.read()).get("errorCode", "")
        except Exception:
            code = ""
        return e.code, code
    except Exception:
        return None, None


def find_dc(tenant):
    """S21/S22 on a garbage site means tenant+dc are real. 422 means absent."""
    for dc in DCS:
        st, info = probe(tenant, dc, SENTINEL, timeout=12)
        if st in (404, 403) and info in ("S21", "S22"):
            return dc
    return None


def site_variants(t):
    T, U = t.capitalize(), t.upper()
    out, seen = [], set()
    for s in ["External", "Careers", "External_Career_Site", "ExternalCareers",
              "Global", "Search", "Jobs", "careers", "external", "CorporateCareers",
              "EXT", "GlobalCareers", "US", "External_Careers", "ExternalSite",
              "Professional", "PROD", "MainCareers", "ExternalCareerSite",
              "CareerSite", "Careers_External", "ext", t, T,
              f"{t}careers", f"{T}Careers", f"{t}_careers", f"{T}_Careers",
              f"{T}_External", f"{t}jobs", f"{T}Jobs", f"{t}-careers",
              f"{t}_External", f"{t}_jobs", f"{U}", f"{U}_Careers"]:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


WD_URL_RE = re.compile(
    r"([A-Za-z0-9_-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-zA-Z-]{2,5}/)?([A-Za-z0-9_-]+)")


def careers_scrape(domain):
    """Most reliable step: read the careers page, pull the literal WD URL."""
    for path in ["/careers", "/en/careers", "/careers/", "/company/careers",
                 "/about/careers", "/"]:
        for scheme in ["https://www.", "https://"]:
            try:
                req = urllib.request.Request(scheme + domain + path,
                                             headers={"User-Agent": UA["User-Agent"]})
                with urllib.request.urlopen(req, timeout=15) as r:
                    m = WD_URL_RE.search(r.read().decode("utf-8", "replace"))
                    if m:
                        return m.groups()
            except Exception:
                pass
    return None


def resolve(name, tenants, domain=None):
    """Full three-stage resolution for one company."""
    for t in tenants:
        dc = find_dc(t)
        if not dc:
            continue
        for s in site_variants(t):
            st, total = probe(t, dc, s, timeout=12)
            if st == 200:
                return (name, t, dc, s, total, "site-brute")
        if domain:
            g = careers_scrape(domain)
            if g:
                t2, dc2, s2 = g
                st, total = probe(t2, dc2, s2, timeout=15)
                if st == 200:
                    return (name, t2, dc2, s2, total, "careers-scrape")
        return (name, t, dc, None, None, "tenant-only")
    if domain:
        g = careers_scrape(domain)
        if g:
            t2, dc2, s2 = g
            st, total = probe(t2, dc2, s2, timeout=15)
            if st == 200:
                return (name, t2, dc2, s2, total, "careers-scrape")
    return (name, None, None, None, None, "not-found")


def selfcheck():
    """Never trust a run that has not been control-tested first."""
    bad = find_dc("zzfaketenant99")
    good = find_dc("micron")
    print(f"CONTROL fake tenant -> {bad} (expect None)")
    print(f"CONTROL micron      -> {good} (expect wd1)")
    if bad is not None or good != "wd1":
        sys.exit("CONTROL FAILED - do not trust these results")


# Companies to resolve are passed on the command line, one argument each:
#   python tools/discover_workday.py "Display Name:tenant1,tenant2:careers-domain.com" ...
# With no arguments, the placeholder below runs (it is expected to find nothing).
EXAMPLE = {"Example Co": (["exampleco"], "example.com")}


def parse_args(argv):
    """Turn "Name:tenant1,tenant2:domain" arguments into {name: ([tenants], domain)}."""
    out = {}
    for a in argv:
        parts = a.split(":")
        if len(parts) != 3:
            sys.exit(f'bad argument {a!r}: expected "Name:tenant1,tenant2:domain"')
        name, tenants, domain = (p.strip() for p in parts)
        out[name] = ([t.strip() for t in tenants.split(",") if t.strip()], domain)
    return out

if __name__ == "__main__":
    CANDIDATES = parse_args(sys.argv[1:]) or EXAMPLE
    selfcheck()
    print()
    results = []
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(resolve, n, t, d) for n, (t, d) in CANDIDATES.items()]
        for f in cf.as_completed(futs):
            r = f.result()
            results.append(r)
            flag = "LIVE " if r[4] is not None else "     "
            print(f"{flag} {r[0]:24s} {r[1]}.{r[2]}/{r[3]} total={r[4]} [{r[5]}]")
    json.dump(results, open("_workday_found8.json", "w"), indent=1)
    print(f"\nLIVE: {sum(1 for r in results if r[4] is not None)} of {len(results)}")
