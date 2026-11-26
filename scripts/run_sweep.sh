#!/bin/bash
# Unattended runner for job_sweep.py
# Invoked by a LaunchAgent (see examples/launchd/com.example.jobsweep.plist)
#
# DIVISION OF LABOR:
#   - WHEN it runs  -> the LaunchAgent plist
#   - WHAT happens  -> this file
# Schedule (WHEN) lives in the plist; run behavior (WHAT) lives here.
#
# The example plist starts at 01:00 so a multi-hour run finishes before morning.

SWEEP_DIR="${SWEEP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"   # defaults to the repo root
LOGDIR="$SWEEP_DIR/sweep_logs"
STATUS="$LOGDIR/STATUS.txt"

cd "$SWEEP_DIR" || exit 1
mkdir -p "$LOGDIR"

# --- Optional mirror to a synced folder (e.g. iCloud Drive) ----------------
# Copies each finished run to a synced folder for review on another device.
# COPY ONLY: the script, venv and sweep_logs stay local (lesson from an earlier
# accidental move of the whole folder into iCloud). NON-FATAL: a failure never changes the exit
# code; it appends "WARN: iCloud mirror failed" to STATUS.txt and the error text
# goes to sweep_logs/icloud_mirror.err. Mirror name comes from the run's own
# start stamp (sweep_YYYYMMDD_HHMMSS.log -> sweep_YYYY-MM-DD_HHMM.log).
# Optional mirror target (e.g. a synced folder). Empty = mirroring is OFF.
MIRROR_DIR="${MIRROR_DIR:-}"
MIRROR_ERR="$LOGDIR/icloud_mirror.err"

MIRROR_MANIFEST="$LOGDIR/icloud_mirror.manifest"

FINDER_TIMEOUT=45

_trash_via_finder() {
    # Needs one-time Automation approval (bash -> Finder), granted once.
    # A missing file is a success (already gone). HARD KILL TIMER: the
    # AppleScript "with timeout" does NOT cover time spent waiting on a TCC
    # prompt (observed: osascript blocked 3+ min). If the grant is ever
    # reset, an unanswered prompt at 1am would hang the job, and launchd will
    # not start the next scheduled sweep while this one is still running. So
    # osascript is killed after FINDER_TIMEOUT seconds -> non-zero -> WARN.
    local pid watcher rc
    /usr/bin/osascript - "$1" <<'APPLESCRIPT' &
on run argv
    set hfsPath to (POSIX file (item 1 of argv)) as text
    with timeout of 30 seconds
        tell application "Finder"
            if exists file hfsPath then delete file hfsPath
        end tell
    end timeout
end run
APPLESCRIPT
    pid=$!
    ( sleep "$FINDER_TIMEOUT"; kill "$pid" 2>/dev/null ) 2>/dev/null &
    watcher=$!
    wait "$pid"; rc=$?
    pkill -P "$watcher" 2>/dev/null; kill "$watcher" 2>/dev/null; wait "$watcher" 2>/dev/null
    [ "$rc" -ne 0 ] && echo "trash via Finder failed or timed out (rc=$rc): $1" >&2
    return $rc
}

_prune_icloud_mirror() {
    # Keep the 20 newest mirrored logs. Under launchd, TCC lets this job WRITE
    # into iCloud Drive but denies LISTING the folder (verified),
    # so pruning never reads the directory: a local manifest records every
    # mirrored name. rm by exact path is ALSO denied under launchd
    # (verified), so old logs go to the Trash via Finder instead (iCloud
    # trash, recoverable ~30 days). A failed delete stays in the manifest so
    # the next run retries it.
    local name="$1" sorted total excess old keep failed="" rc=0
    touch "$MIRROR_MANIFEST" || return 1
    grep -qxF "$name" "$MIRROR_MANIFEST" || echo "$name" >> "$MIRROR_MANIFEST" || return 1
    sorted="$(grep -E '^sweep_[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{4}\.log$' "$MIRROR_MANIFEST" | sort -u)"
    total=$(printf '%s\n' "$sorted" | grep -c .)
    excess=$(( total - 20 ))
    if [ "$excess" -gt 0 ]; then
        for old in $(printf '%s\n' "$sorted" | head -n "$excess"); do
            _trash_via_finder "$MIRROR_DIR/$old" || { failed="$failed$old"$'\n'; rc=1; }
        done
    fi
    keep="$(printf '%s\n' "$sorted" | tail -n 20)"
    printf '%s%s\n' "$failed" "$keep" | grep . | sort -u > "$MIRROR_MANIFEST.tmp" \
        && mv "$MIRROR_MANIFEST.tmp" "$MIRROR_MANIFEST" || return 1
    return $rc
}

mirror_to_icloud() {
    local base name
    base="$(basename "$(readlink "$LOGDIR/LATEST.log")" .log)"
    if [[ "$base" =~ ^sweep_([0-9]{4})([0-9]{2})([0-9]{2})_([0-9]{4})[0-9]{2}$ ]]; then
        name="sweep_${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]}_${BASH_REMATCH[4]}.log"
    else
        name="sweep_$(date +%Y-%m-%d_%H%M).log"
    fi
    echo "--- $(date '+%Y-%m-%d %H:%M:%S') mirror attempt: $name" >> "$MIRROR_ERR"
    # Explicit && chain, not set -e: errexit is silently ignored inside a
    # tested subshell, so it would never catch a failure here.
    if mkdir -p "$MIRROR_DIR" 2>>"$MIRROR_ERR" \
       && cp -L "$LOGDIR/LATEST.log" "$MIRROR_DIR/$name" 2>>"$MIRROR_ERR" \
       && cp "$STATUS" "$MIRROR_DIR/STATUS.txt" 2>>"$MIRROR_ERR" \
       && _prune_icloud_mirror "$name" 2>>"$MIRROR_ERR"; then
        return 0
    fi
    echo "WARN: iCloud mirror failed" >> "$STATUS"
    return 1
}

# ONE-SHOT MIRROR TEST. touch MIRROR_TEST_ONCE and the next invocation (by hand
# or via launchctl kickstart) skips the sweep, re-mirrors the most recent
# finished run, and exits -- tests the launchd/TCC path in seconds instead of a
# 3-hour sweep. Sentinel is removed first, so it can never skip a real run twice.
if [ -f "$SWEEP_DIR/MIRROR_TEST_ONCE" ]; then
    rm -f "$SWEEP_DIR/MIRROR_TEST_ONCE"
    [ -n "$MIRROR_DIR" ] || { echo "MIRROR TEST: MIRROR_DIR is not set"; exit 1; }
    if mirror_to_icloud; then echo "MIRROR TEST: OK"; exit 0; fi
    echo "MIRROR TEST: FAILED (see $MIRROR_ERR)"; exit 1
fi

STAMP="$(date +%Y%m%d_%H%M%S)"
LOG="$LOGDIR/sweep_$STAMP.log"
START_EPOCH=$(date +%s)

# Stable pointer: LATEST.log is always the most recent run, so there is one
# path to open and the name never changes.
ln -sfn "$LOG" "$LOGDIR/LATEST.log"

{
  echo "STATE:    RUNNING"
  echo "STARTED:  $(date '+%a %Y-%m-%d %H:%M:%S')"
  echo "LOG:      $LOG"
} > "$STATUS"

echo "=== job_sweep.py started $(date) ===" >> "$LOG"

# ONE-SHOT --fresh. Drop a file named RUN_FRESH_ONCE in SWEEP_DIR
# and the NEXT scheduled run adds --fresh, then deletes the sentinel so the run
# after that is normal again. Same principle as AI_PAUSED_UNTIL: no flag to
# remember on every run, and no risk of --fresh silently becoming permanent and
# re-scoring the whole corpus through the paid API three times a week.
# The sentinel is removed BEFORE the sweep starts, so a crash mid-run cannot
# leave it armed for the next one. Create it with:  touch "RUN_FRESH_ONCE"
FRESH_FLAG=""
if [ -f "$SWEEP_DIR/RUN_FRESH_ONCE" ]; then
    FRESH_FLAG="--fresh"
    rm -f "$SWEEP_DIR/RUN_FRESH_ONCE"
    echo "--- RUN_FRESH_ONCE sentinel found: running with --fresh, sentinel cleared ---" >> "$LOG"
    echo "STATE:    RUNNING (--fresh, one-shot)" > "$STATUS"
fi

# caffeinate -i blocks idle system sleep for the life of THIS process only.
# The assertion is released when the sweep exits, so nothing is left holding
# the Mac awake afterwards.
/usr/bin/caffeinate -i venv/bin/python3 job_sweep.py $FRESH_FLAG >> "$LOG" 2>&1
RC=$?

END_EPOCH=$(date +%s)
MINS=$(( (END_EPOCH - START_EPOCH) / 60 ))

if [ "$RC" -eq 0 ]; then
    STATE="COMPLETE"
else
    STATE="FAILED (exit $RC)"
fi

# Headline counts pulled from the sweep's own report lines, best effort.
SUMMARY="$(grep -a -i -E "MATCH|NEAR-MISS|DROPPED AT PREFLIGHT" "$LOG" 2>/dev/null | tail -5)"

echo "=== finished $(date) - exit code $RC - ${MINS} min ===" >> "$LOG"

{
  echo "STATE:    $STATE"
  echo "STARTED:  $(date -r "$START_EPOCH" '+%a %Y-%m-%d %H:%M:%S')"
  echo "FINISHED: $(date '+%a %Y-%m-%d %H:%M:%S')"
  echo "RUNTIME:  ${MINS} min"
  echo "LOG:      $LOG"
  echo ""
  echo "$SUMMARY"
} > "$STATUS"

# Retain the 20 most recent run logs, delete older ones.
ls -1t "$LOGDIR"/sweep_*.log 2>/dev/null | tail -n +21 | while read -r old; do
    rm -f "$old"
done

# Mirror into iCloud last, after LATEST.log and STATUS.txt are final. Non-fatal.
[ -n "$MIRROR_DIR" ] && { mirror_to_icloud || true; }

/usr/bin/osascript -e "display notification \"${STATE} in ${MINS} min\" with title \"Job Sweep\"" 2>/dev/null || true

exit $RC
