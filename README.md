# job-sweep

A personal job-search pipeline for security and GRC analyst roles. It pulls
postings from job boards and employers' own applicant-tracking systems, filters
them against explicit, tested rules, scores what survives, and writes a short
decision list: **APPLY**, **REVIEW** or **PASS**, each with the rule that
decided it.

It runs unattended on a schedule and is built around one idea: **every rule
that hides a posting must be visible, explainable and covered by a test.**

> Built with AI-assisted development. I designed the rules, decided every
> policy, verified each regression fixture against a real posting, and operate
> the tool; much of the code was written with an AI coding assistant.

---

## What it does

1. **Fetches** postings from several source types:
   - Aggregators via [JobSpy](https://github.com/speedyapply/JobSpy) (Indeed, Google, LinkedIn)
   - Dice (HTML search cards)
   - Direct ATS boards: Greenhouse, Lever, Ashby, SmartRecruiters, Rippling, Jobvite
   - Workday tenants through the CXS JSON API
   - A company watch list for employers with no pollable board
2. **Filters at preflight** with named rules (~28 reason codes): title band,
   federal clearance, government and defense employers, staffing firms, non-US
   locations, salary floor, contract terms, stated application deadlines, and more.
   Every drop is written to a JSON file with its reason.
3. **Scores** survivors with a keyword model, then optionally with Claude
   (Haiku). The AI can only **lower** a score, never raise it. Every documented
   model fabrication ran in the promotion direction, so promotion was removed.
4. **Decides** (`sweep_decide.py`): spends the evidence already in hand and
   returns APPLY / REVIEW / PASS. REVIEW is reserved for a material fact that
   is genuinely unknowable from the posting text.
5. **Reports** to the console, `DECISIONS_LATEST.md`, and timestamped JSON
   (matches, near-misses, preflight rejects).

## Design principles

- **Cap, don't hide, when unsure.** Ambiguous location or pay sinks a row into
  the near-miss band with a printed reason instead of deleting it.
- **First-party data beats aggregators.** When an employer's own ATS record and
  an aggregator disagree on location or work model, the employer wins.
- **Check what the source already gives you.** Several bugs came from fields the
  source exposed and the integration ignored (`remoteType`, `salary_max`,
  `employment_type`, a LinkedIn description flag).
- **A policy reversal is not a bug.** When a deliberate rule change breaks a
  fixture, the fixture is retired in place with a comment, not patched away.

## Repository layout

```
job_sweep.py               fetch, preflight, scoring, report
sweep_decide.py            APPLY / REVIEW / PASS decision layer
config.example.py          sample configuration (all values fictional)
tests/test_sweep_filters.py  regression harness (856 checks)
tests/fixture_config.py    policy values the fixtures were verified against
scripts/run_sweep.sh       unattended runner: log rotation, STATUS.txt, one-shot --fresh
scripts/check_sweep.sh     morning check that the scheduled run completed
examples/launchd/          example macOS LaunchAgents for both scripts
tools/discover_workday.py  finds Workday tenant / data-center / site triples
```

## Setup

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp config.example.py config.py          # private, git-ignored; edit your values
mkdir -p files && cp .env.example files/.env   # add ANTHROPIC_API_KEY for AI scoring
```

`config.py` holds everything personal: the candidate profile given to the
scorer, search queries and locations, boards to poll, pay floors, the home
metro, the staffing allowlist and tooling gaps. The script loads
`$JOB_SWEEP_CONFIG`, then `config.py`, then `config.example.py`.

## Running

```bash
venv/bin/python3 job_sweep.py            # normal run (uses the seen-jobs cache)
venv/bin/python3 job_sweep.py --noscore  # keyword scoring only, no API calls
venv/bin/python3 job_sweep.py --fresh    # ignore the cache and re-score everything
venv/bin/python3 job_sweep.py --verify   # health-check every board, report dead slugs
```

For scheduled runs, see `scripts/run_sweep.sh` and the example LaunchAgents.
Placing a file named `RUN_FRESH_ONCE` in the repo root makes the next scheduled
run add `--fresh` once and then delete the file.

## Tests

```bash
venv/bin/python3 tests/test_sweep_filters.py
```

856 checks. Fixtures are real postings (or synthetic rows encoding a stated
policy) with a hand-verified verdict. The harness always loads
`tests/fixture_config.py`, never a private config. Add a fixture whenever a
posting slips through or is wrongly dropped, and run the harness before
shipping any filter change.

## Known limitations

- LinkedIn no longer exposes an external apply URL on unauthenticated pages, so
  LinkedIn rows cannot be resolved to the employer's ATS automatically.
- Posting dates mean different things across sources (last-touched, last-updated,
  or absent), so age is a soft scoring signal, not a filter.
- The score-combination branch lives inline in `run()` and has no direct test.
- Blocklists are not exhaustive; staffing firms and defense contractors with
  new names keep appearing.
- Several rules are tuned to one search (security/GRC analyst, one home metro,
  US only) and would need config changes for another profile.

## License

No license file is included yet; all rights reserved by default.
