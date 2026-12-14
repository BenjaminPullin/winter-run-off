---
name: update-site
description: Refresh the Winter Run-Off leaderboard page now. Use when Ben says "update the website", "refresh the leaderboard", "sync the runs", or asks for the current standings. Starts the sync workflow, waits for the deploy, reports standings.
---

# Update the leaderboard

1. Run `scripts/refresh.sh` (or `scripts/refresh.sh <Name>` if one runner was named), with a
   Bash timeout of 600000. It starts the "Sync leaderboard" workflow on `main`, waits for
   the deploy, and prints the standings plus any sync problems.
2. Before running it, if this branch has commits that aren't on `origin/main` (check with
   `git log origin/main..HEAD`), push the branch and mention that they still need merging.
   They don't affect the refresh.
3. Report in a few lines: whether it deployed, the standings, and any `SYNC PROBLEM` line
   (usually an expired Garmin key: that runner needs a new key in the repo secret).

## If it fails

- Exit 2 (`REFUSED`, HTTP 403 "Resource not accessible by integration"): the Claude GitHub
  App lacks Actions write access to this repo. Say so and give Ben the one-click path:
  GitHub → Actions → Sync leaderboard → Run workflow. The access fix is to install the
  Claude GitHub App on the repo (https://github.com/apps/claude/installations/select_target)
  or reconnect GitHub at https://claude.ai/connect-github. Don't push to `main`, push
  an empty commit, or re-run an old run to trigger it instead.
- Exit 3: give the run link, and say it may still finish.
- Exit 4: open the failed job's log (`gh api repos/benjaminpullin/winter-run-off/actions/runs/<id>/jobs`),
  find the failing step and explain it. A "Build page" failure is usually a typo in
  `manual_runs.csv` or `review.csv`; the runs are still saved.
