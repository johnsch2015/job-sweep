#!/bin/bash
# Morning verification for the job sweep.
# Invoked by com.example.jobsweep.check shortly after the scheduled run should finish.
#
# Does NOT run the sweep. It answers one question: is there a completed run
# from today waiting? If not, it says so loudly rather than leaving silence.
#
# Design lessons from a real failure this logic once got wrong:
#   1. A missed run is NOT automatically a power/wake problem. For several days the
#      LaunchAgent died instantly with exit 126 (permission denied) because the
#      folder lived in ~/Desktop, which macOS TCC blocks for launchd-spawned
#      bash. STATUS.txt confidently blamed a shutdown. It was wrong for days.
#      This script now READS the evidence instead of guessing.
#   2. The alert only ever landed inside the folder being watched, so when the
#      watchdog itself was blocked, nothing reported it. It now also writes
#      ~/SWEEP_ALERT.txt, OUTSIDE the watched folder, breaking the shared
#      failure domain.

SWEEP_DIR="${SWEEP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"   # defaults to the repo root
AGENT_LABEL="${AGENT_LABEL:-com.example.jobsweep}"   # label of the sweep LaunchAgent
LOGDIR="$SWEEP_DIR/sweep_logs"
STATUS="$LOGDIR/STATUS.txt"
ALERT="$HOME/SWEEP_ALERT.txt"
TODAY="$(date +%Y%m%d)"

LATEST="$(ls -1t "$LOGDIR"/sweep_"$TODAY"_*.log 2>/dev/null | head -1)"

# --- evidence gathering, not guessing -------------------------------------
AGENT_LINE="$(launchctl list 2>/dev/null | awk -v l="$AGENT_LABEL" '$3==l')"
AGENT_RC="$(echo "$AGENT_LINE" | awk '{print $2}')"
ERR_TAIL="$(tail -3 "$LOGDIR/launchd.err" 2>/dev/null)"
WAKE="$(pmset -g sched 2>/dev/null | grep -i 'wake at' | head -1)"

diagnose() {
    echo "DIAGNOSIS - check in this order:"
    echo ""
    if [ -z "$AGENT_LINE" ]; then
        echo "  [!] LaunchAgent ${AGENT_LABEL} is NOT LOADED."
        echo "      Fix: launchctl bootstrap gui/\$(id -u) \\"
        echo "           ~/Library/LaunchAgents/${AGENT_LABEL}.plist"
    elif [ "$AGENT_RC" = "126" ]; then
        echo "  [!] Last exit status 126 = PERMISSION DENIED."
        echo "      The agent fired but could not READ the script. This is NOT"
        echo "      a power or wake problem."
        echo "      Most likely: the folder was moved into ~/Desktop, ~/Documents"
        echo "      or ~/Downloads. macOS TCC blocks launchd-spawned bash there."
        echo "      Fix: keep the folder at $SWEEP_DIR"
    elif [ -n "$AGENT_RC" ] && [ "$AGENT_RC" != "0" ] && [ "$AGENT_RC" != "-" ]; then
        echo "  [!] Last exit status $AGENT_RC - the agent ran and failed."
        echo "      See launchd.err below and LATEST.log."
    else
        echo "  [ok] Agent loaded, last exit status: ${AGENT_RC:-none recorded}"
        echo "       No permission fault. Power/wake is now the likely cause:"
        echo "       - Mac must be on AC and asleep-or-awake, never shut down"
        echo "         (M1 cannot power on from a schedule)"
        if [ -z "$WAKE" ]; then
            echo "  [!] No scheduled wake found in pmset."
            echo "      Fix: sudo pmset repeat wake MWF 00:55:00"
        else
            echo "  [ok] $WAKE"
        fi
    fi
    echo ""
    if [ -n "$ERR_TAIL" ]; then
        echo "  launchd.err (last 3 lines):"
        echo "$ERR_TAIL" | sed 's/^/    /'
    else
        echo "  launchd.err is empty (no launch-time error recorded)."
    fi
}

# raise_alert <headline> [skip_diagnosis]
# Pass a second arg to suppress the power/wake diagnosis - it is only
# meaningful when a run FAILED TO PRODUCE OUTPUT. A sweep that is simply
# still running is not a power problem, and saying so would repeat exactly
# the wrong-diagnosis failure this rewrite exists to fix.
raise_alert() {
    {
      echo "JOB SWEEP ALERT - $(date '+%a %Y-%m-%d %H:%M:%S')"
      echo "=================================================="
      echo "$1"
      echo ""
      if [ -z "$2" ]; then
          diagnose
      else
          echo "The agent started normally; this is a RUNTIME duration issue,"
          echo "not a launch, power, or wake failure. Check LATEST.log to see"
          echo "where it is, and whether --fresh made this run unusually long."
      fi
      echo ""
      echo "Full status: $STATUS"
      echo "Latest log:  $LOGDIR/LATEST.log"
      echo ""
      echo "This file lives OUTSIDE the sweep folder on purpose, so it still"
      echo "appears when the sweep folder itself is unreadable. Delete it once"
      echo "the run is healthy - the next good run clears it automatically."
    } > "$ALERT"
}

if [ -z "$LATEST" ]; then
    MSG="NO RUN TODAY - see ~/SWEEP_ALERT.txt"
    {
      echo "STATE:    NO RUN TODAY"
      echo "CHECKED:  $(date '+%a %Y-%m-%d %H:%M:%S')"
      echo ""
      echo "No sweep log exists for $TODAY."
      echo ""
      diagnose
    } > "$STATUS"
    raise_alert "No sweep log exists for $TODAY - the run never produced output."

elif grep -q "^STATE:    COMPLETE" "$STATUS" 2>/dev/null; then
    MINS="$(grep '^RUNTIME:' "$STATUS" | awk '{print $2}')"
    MSG="Results ready (${MINS} min run)."
    rm -f "$ALERT"

elif grep -q "^STATE:    RUNNING" "$STATUS" 2>/dev/null; then
    MSG="STILL RUNNING at 6:25 - results not ready yet."
    {
      echo ""
      echo "WARNING: still running at $(date '+%H:%M') - started too late or ran long."
    } >> "$STATUS"
    raise_alert "Sweep was still RUNNING at $(date '+%H:%M') - it started too late or ran long." skip

else
    MSG="Run FAILED - see ~/SWEEP_ALERT.txt"
    raise_alert "Sweep reported a FAILED state in STATUS.txt."
fi

/usr/bin/osascript -e "display notification \"${MSG}\" with title \"Job Sweep 6:25 check\"" 2>/dev/null || true
exit 0
