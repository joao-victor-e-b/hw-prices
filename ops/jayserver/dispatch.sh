#!/bin/sh
# hw-prices: start a GitHub Actions run at its slot (workflow_dispatch).
#
#   dispatch.sh scan.yml focus-used|focus-new|broad
#   dispatch.sh report.yml report     # the Monday report, sent for real
#   dispatch.sh report.yml dry        # test: prints the report in Actions, sends nothing
#
# Run by cron on jayserver (crontab.txt next to this file; server clock in
# UTC). The slot is the minute this starts; the workflow snaps it to the job's
# cron time and skips a slot that already ran (src/slots.py), so this and
# GitHub's own crons never run one slot twice.
#
# Token: a fine-grained GitHub token for this one repository with
# "Actions: Read and write" and nothing else, in the file below (mode 600).
# It is sent to curl on stdin (-H @-), never as an argument, and never logged.
# One line per call goes to $LOG: time, workflow, job, slot, HTTP status.
set -u

REPO=joao-victor-e-b/hw-prices
TOKEN_FILE=${HW_DISPATCH_TOKEN_FILE:-$HOME/.config/hw-prices/dispatch-token}
LOG=${HW_DISPATCH_LOG:-$HOME/hw-prices-trigger/dispatch.log}

wf=${1:-}
job=${2:-}
slot=$(date -u +%Y-%m-%dT%H:%MZ)
case "$wf:$job" in
  scan.yml:focus-used|scan.yml:focus-new|scan.yml:broad)
    body="{\"ref\":\"main\",\"inputs\":{\"job\":\"$job\",\"slot\":\"$slot\"}}" ;;
  report.yml:report)
    body="{\"ref\":\"main\",\"inputs\":{\"dry\":\"false\",\"slot\":\"$slot\"}}" ;;
  report.yml:dry)
    body="{\"ref\":\"main\",\"inputs\":{\"dry\":\"true\"}}" ;;
  *)
    echo "usage: $0 scan.yml focus-used|focus-new|broad | report.yml report|dry" >&2
    exit 64 ;;
esac

mkdir -p "$(dirname "$LOG")"
log() { printf '%s %s %s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$wf" "$job" "$slot" "$*" >> "$LOG"; }

if [ ! -r "$TOKEN_FILE" ]; then
  log "FAILED: no token file"
  exit 1
fi

resp=$(mktemp)
trap 'rm -f "$resp"' EXIT
tries=0
while :; do
  tries=$((tries + 1))
  code=$(printf 'Authorization: Bearer %s\n' "$(cat "$TOKEN_FILE")" |
    curl -sS -o "$resp" -w '%{http_code}' --max-time 30 -X POST -H @- \
      -H 'Accept: application/vnd.github+json' -H 'X-GitHub-Api-Version: 2022-11-28' \
      -d "$body" "https://api.github.com/repos/$REPO/actions/workflows/$wf/dispatches" 2>/dev/null)
  case "$code" in
    200|204) log "ok $code"; exit 0 ;;
    000|429|5??) [ "$tries" -lt 3 ] && { sleep $((tries * 20)); continue; } ;;
  esac
  msg=$(jq -r '.message // empty' "$resp" 2>/dev/null | tr -s '\n' ' ' | cut -c1-200)
  log "FAILED HTTP $code after $tries tries: ${msg:-no message}"
  exit 1
done
