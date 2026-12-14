# Winter Run-Off: Garmin running leaderboard

**Live page: https://benjaminpullin.github.io/winter-run-off/

An hourly GitHub Action pulls each runner's activities from the Garmin Personal API, scores
them in ITRA km-effort (distance + 1 km per 100 m climbed) and publishes a static leaderboard
to GitHub Pages. It needs no server, no database and no logins.

```
config.json        dates, rules, runners and the secret name holding each key
sync.py            Garmin -> data/<runner>.json  (keeps old data if a key fails)
scoring.py         the rules: filters, km-effort, flags, standings  (no network)
render.py          data -> site/index.html + site/runs.json
demo.py            preview the page with made-up runs, no keys needed
manual_runs.csv    runs added by hand (watch died, key revoked)
review.csv         approve/exclude runs flagged for implausible climb
tests/             pytest suite
requirements-ci.txt  hash-pinned packages for the Action (regenerate from requirements-ci.in)
.github/workflows/sync.yml
```

## 1. Check it locally with your own key (Wed 9 Dec)

Python 3.12+ is required by Garmin's client.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest                                   # everything should pass
python demo.py && open site/index.html   # preview with fake data

export GARMIN_KEY_BEN='paste-your-key'   # never commit this
```

The one unknown is Garmin's exact field names. Point the window at last week to check them:
set `"start": "2026-12-01"` and `"end": "2026-12-08"` in `config.json`, then

```bash
python sync.py --only Ben --sample
```

- `samples/ben-activity.json` is one raw activity. It's git-ignored because it can contain
  your GPS start point. Check that it has `distance` (metres), `elevationGain` (metres),
  `activityType.typeKey` and `startTimeGMT` (runs are judged on UK time from this, so a
  runner abroad isn't scored on their local clock; `startTimeLocal` is only a fallback).
- `data/ben.json` should list last week's runs with sensible km and climb.
- If a field has a different name, add it to the fallbacks in
  `parse_garmin_activity()` in `scoring.py`. The log names the keys it found;
  `python sync.py --only Ben --verbose` shows the full error (keep that output to yourself).
- `python render.py && open site/index.html`.

Put the dates back to `2026-12-14` / `2026-12-31` and delete `data/*.json` afterwards.

## 2. Put it on GitHub (Sat 12 Dec)

1. Create a **private** repo and push this folder to `main`.
2. **Settings → Secrets and variables → Actions → New repository secret**: add
   `GARMIN_KEY_BEN`, `GARMIN_KEY_A`, `GARMIN_KEY_B`, `GARMIN_KEY_C`, one key each, pasted on one line.
   (A key with a space or line break in it is refused before it's sent anywhere.)
   Also worth setting: **Settings → Actions → General → Allow actions created by GitHub**
   only (the workflow uses nothing else).
3. Edit the runner names in `config.json` ("Friend A" → their real first name). If you
   change a `secret` name, change the matching `env:` line in `.github/workflows/sync.yml`.
4. **Settings → Pages → Build and deployment → Source: GitHub Actions.**
   Pages from a private repo needs GitHub Pro, which is free with the
   [Student Developer Pack](https://education.github.com/pack). Without it, make the repo
   public. Keys stay secret either way, but `data/` (and its git history) would then be
   public. For each run of a counted type it holds the start time to the second, the
   Garmin activity ID, distance, climb, descent and duration; walks, rides and other
   activities aren't saved, and there's no GPS, heart rate or run name. The page itself is
   always public. An activity ID opens that run on Garmin Connect, map included, if its
   privacy is set to Everyone, so everyone should check **Garmin Connect → Settings →
   Privacy → Activities**.
5. **Actions → Sync leaderboard → Run workflow.** The page URL appears on the run's
   deploy step. After that it runs every hour at :17.

## 3. Dry run (Sun 13 Dec)

Set the dates to `2026-12-07` / `2026-12-13`, commit, and let the workflow run. Check each
person's total by hand against Garmin Connect. Then set the real dates back, delete
`data/*.json`, commit, and send the link round.

## Adding a runner later

A spare secret, `GARMIN_KEY_D`, is already wired into the workflow; nothing uses it, and the
page doesn't change, until a runner in `config.json` names it.

1. Have them send the key as plain text (copying from some chat apps adds spaces or swaps
   characters). Copy it, then run this in a terminal. It goes straight from the clipboard to
   GitHub, never on screen or in a file or your shell history:
   `pbpaste | tr -d '[:space:]' | gh secret set GARMIN_KEY_D`
2. Add `{"name": "Their name", "secret": "GARMIN_KEY_D"}` to `runners` in `config.json`,
   commit and push. The push runs a sync; check the log says `<name>: N runs in window`.

For another after that, add a `GARMIN_KEY_E` line to the `env:` block in `sync.yml` the same way.
Keys never go in this repo, in chat, or in a `.env` here: only in repo secrets.

## During the competition

- **A run is flagged** ("Waiting for a check" on the page): it climbs more than 150 m per km.
  Look at it in Garmin Connect, then add a line to `review.csv`:
  `17123456789,approve,checked - Haldon hill reps` (or `exclude`). The page shows the ID
  to use; a hand-added run has one like `manual-3f2a9c1d`, which stays the same however
  you reorder `manual_runs.csv` (edit the run itself and it gets a new one).
- **A run is missing** (key revoked, watch died): add it to `manual_runs.csv`:
  `Ben,2026-12-20,09:15,8.2,120,watch died`. It shows on the page as added by hand.
  Saving from Excel is fine (`20/12/2026` dates work too). A typo fails the "Build page"
  step and GitHub emails you; new runs are still saved, and the page catches up once
  it's fixed.
- **"Sync problems" banner:** usually an expired or deleted key. That runner's earlier runs
  are kept. Get a new key and update the secret.
- Every rule lives in `config.json`: dates, climb ratio, optional descent bonus
  (`metres_descent_per_bonus_km`, e.g. 300), minimum distance, flag threshold and which
  Garmin activity types count.

## Making the hourly refresh reliable

GitHub runs scheduled workflows only when it has spare capacity, and it skips the rest
without saying so. Here it ran 9 of the ~140 hourly syncs between 9 and 14 Dec, so the page
can go 10+ hours without updating (it says "may be out of date" after 3). Running at :17
rather than on the hour hasn't helped. An outside timer that presses "Run workflow" through
GitHub's API does. It takes about 10 minutes:

1. **A token that can only start workflows here.** GitHub → Settings → Developer settings →
   Personal access tokens → **Fine-grained tokens** → Generate. Repository access: *Only
   select repositories* → `winter-run-off`. Permissions → Repository → **Actions: Read and
   write** (nothing else). Expiration: a custom date in early January.
2. **A timer.** At [cron-job.org](https://cron-job.org) (free), create a cron job:
   - URL: `https://api.github.com/repos/benjaminpullin/winter-run-off/actions/workflows/sync.yml/dispatches`
   - Schedule: every hour at minute **47** (so it doesn't clash with GitHub's own :17)
   - Advanced → Request method **POST**; headers
     `Authorization: Bearer <the token>`, `Accept: application/vnd.github+json`,
     `X-GitHub-Api-Version: 2022-11-28`; request body
     `{"ref":"main","inputs":{"scheduled":"true"}}`
3. Press **Test run**. GitHub should answer `204` and a new run should appear under Actions
   (`401`/`403`: a wrong token or permission; `422`: a typo in the body).

`"scheduled": "true"` makes it behave like GitHub's hourly run, so it stops pulling once
the final result is in. GitHub's cron stays on as a backup; when both fire in the same
hour, Garmin just gets one extra set of requests. The token lives on a third-party site.
It can start, cancel, re-run and delete workflow runs in this repo, but it can't read the
Garmin keys or change any code. Delete it, and the cron job, in the wind-down.

## The finish (midnight, 31 Dec → 1 Jan)

The last day is 31 Dec: a run must **start** before midnight UK time to count, so nothing on
New Year's Day counts. A final sync is scheduled for 00:00 on 1 Jan. If GitHub starts it
late or skips it, the next scheduled run (GitHub's or the outside timer's) does the final
pull for anyone not yet pulled since midnight; runs are judged by their start time, so
a late final pull only picks up more late uploads. The page shows "Final result" and
crowns the winner from midnight. Once every runner has been pulled after midnight,
scheduled runs pull nothing, so the result stays frozen.

A run from the 31st that reaches Garmin Connect after the final sync (a watch that hadn't
synced yet) is missed. If someone says theirs is missing, check it in Garmin Connect, then
**Actions → Sync leaderboard → Run workflow** (or any push) pulls once more (type a
name in the box to pull just that runner); it still only
counts runs that started on or before the 31st.

## Wind-down (Sat 2 Jan)

1. Check the final result. Run the workflow by hand only if a late upload is missing.
2. Everyone deletes their key on Garmin Connect (Settings → Account → Personal API Token).
   This also kills any tokens.
3. Delete the repo secrets and disable the workflow (Actions → Sync leaderboard → ⋯ →
   Disable). The page stays up showing "Final result".
4. If you set up the outside timer: delete the cron job and the fine-grained token.

## Notes

- Garmin's Personal API terms say a key is for its owner's own tools and shouldn't be shared.
  Everyone here has agreed to that risk; keys are 30-day and read-only, and the job makes
  about 6–9 requests an hour.
- Scoring, for the curious: one vertical metre costs about g/η ≈ 9.81/0.25 ≈ 39 J/kg,
  and a flat metre costs about 3.8 J/kg (Minetti et al., *J. Appl. Physiol.* 93, 1039,
  2002). So 100 m up ≈ 1 km flat.
