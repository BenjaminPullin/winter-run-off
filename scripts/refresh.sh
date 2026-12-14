#!/usr/bin/env bash
# Refresh the live leaderboard now: start the "Sync leaderboard" workflow on main, wait for
# it to sync and deploy, then print the standings and any sync problems.
#   scripts/refresh.sh            # everyone
#   scripts/refresh.sh Ollie      # just one runner
# Needs `gh` signed in with Actions write access to the repo. Exit codes: 0 deployed,
# 2 GitHub refused to start it, 3 the run never appeared or timed out, 4 the run failed.
set -uo pipefail
REPO="${REPO:-benjaminpullin/winter-run-off}"
ONLY="${1:-}"
cd "$(dirname "$0")/.."

since=$(date -u -d '-1 min' +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -v-1M +%Y-%m-%dT%H:%M:%SZ)  # GNU, else macOS
if ! out=$(gh api -X POST "repos/$REPO/actions/workflows/sync.yml/dispatches" \
           -f ref=main -f "inputs[only]=$ONLY" 2>&1); then
  echo "REFUSED: GitHub would not start the workflow: $out"
  exit 2
fi

id=""
for _ in $(seq 1 24); do
  id=$(gh api -X GET "repos/$REPO/actions/runs" -f event=workflow_dispatch \
       -f "created=>=$since" -f per_page=1 --jq '.workflow_runs[0].id // empty' 2>/dev/null)
  [ -n "$id" ] && break
  sleep 5
done
[ -z "$id" ] && { echo "TIMEOUT: the run didn't appear within 2 minutes"; exit 3; }
echo "Run: https://github.com/$REPO/actions/runs/$id"

status=""
for _ in $(seq 1 60); do      # up to 10 minutes; the job's own timeout is 12+5
  status=$(gh api "repos/$REPO/actions/runs/$id" --jq '.status' 2>/dev/null)
  [ "$status" = completed ] && break
  sleep 10
done
[ "$status" = completed ] || { echo "TIMEOUT: still running after 10 minutes; check the link"; exit 3; }
gh api "repos/$REPO/actions/runs/$id/jobs" --jq '.jobs[] | "  \(.name): \(.conclusion)"'
conclusion=$(gh api "repos/$REPO/actions/runs/$id" --jq '.conclusion')

# Standings from what's on main now (the run has just committed data/ there).
git fetch -q origin main
tmp=$(mktemp -d)
git worktree add -q --detach "$tmp/main" FETCH_HEAD
(cd "$tmp/main" && python3 render.py >/dev/null && python3 - <<'PY'
import json, pathlib
d = json.load(open("site/runs.json"))
print("Standings (km-effort):")
for s in d["standings"]:
    print(f"  {s['rank']}. {s['runner']}: {s['km_effort']:.1f}  ({s['distance_km']:.1f} km, {s['ascent_m']} m up, {s['runs']} runs)")
for f in sorted(pathlib.Path("data").glob("*.json")):
    r = json.loads(f.read_text())
    if r.get("last_error"):
        print(f"  SYNC PROBLEM {r['runner']}: {r['last_error']} (since {r.get('error_since')})")
PY
)
git worktree remove --force "$tmp/main"; rm -rf "$tmp"
echo "Live page: https://benjaminpullin.github.io/winter-run-off/"
[ "$conclusion" = success ] && exit 0 || { echo "FAILED: run conclusion $conclusion"; exit 4; }
