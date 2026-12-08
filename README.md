# Winter Run-Off: Garmin running leaderboard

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
tests/             pytest suite (34 tests)
.github/workflows/sync.yml
```

## 1. Check it locally with your own key (Wed 9 Dec)

Python 3.12+ is required by Garmin's client.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pytest                                   # should say 34 passed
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
  `activityType.typeKey` and `startTimeLocal`.
- `data/ben.json` should list last week's runs with sensible km and climb.
- If a field has a different name, add it to the fallbacks in
  `parse_garmin_activity()` in `scoring.py`. The log names the keys it found.
- `python render.py && open site/index.html`.

Put the dates back to `2026-12-14` / `2027-01-01` and delete `data/*.json` afterwards.

## 2. Put it on GitHub (Sat 12 Dec)

1. Create a **private** repo and push this folder to `main`.
2. **Settings → Secrets and variables → Actions → New repository secret**: add
   `GARMIN_KEY_BEN`, `GARMIN_KEY_A`, `GARMIN_KEY_B`, one key each.
3. Edit the runner names in `config.json` ("Friend A" → their real first name). If you
   change a `secret` name, change the matching `env:` line in `.github/workflows/sync.yml`.
4. **Settings → Pages → Build and deployment → Source: GitHub Actions.**
   Pages from a private repo needs GitHub Pro, which is free with the
   [Student Developer Pack](https://education.github.com/pack). Without it, make the repo
   public. Keys stay secret either way, but `data/` would then be public: it holds only dates,
   activity types, distance, climb and duration, with no GPS, heart rate or run names.
5. **Actions → Sync leaderboard → Run workflow.** The page URL appears on the run's
   deploy step. After that it runs every hour at :17.

## 3. Dry run (Sun 13 Dec)

Set the dates to `2026-12-07` / `2026-12-13`, commit, and let the workflow run. Check each
person's total by hand against Garmin Connect. Then set the real dates back, delete
`data/*.json`, commit, and send the link round.

## During the competition

- **A run is flagged** ("Waiting for a check" on the page): it climbs more than 150 m per km.
  Look at it in Garmin Connect, then add a line to `review.csv`:
  `17123456789,approve,checked - Haldon hill reps` (or `exclude`).
- **A run is missing** (key revoked, watch died): add it to `manual_runs.csv`:
  `Ben,2026-12-20,09:15,8.2,120,watch died`. It shows on the page as added by hand.
- **"Sync problems" banner:** usually an expired or deleted key. That runner's earlier runs
  are kept. Get a new key and update the secret.
- Every rule lives in `config.json`: dates, climb ratio, optional descent bonus
  (`metres_descent_per_bonus_km`, e.g. 300), minimum distance, flag threshold and which
  Garmin activity types count.

## Wind-down (Sat 2 Jan)

1. Run the workflow once more for the final sync.
2. Everyone deletes their key on Garmin Connect (Settings → Account → Personal API Token).
   This also kills any tokens.
3. Delete the three repo secrets and disable the workflow (Actions → Sync leaderboard → ⋯ →
   Disable). The page stays up showing "Final result".

## Notes

- Garmin's Personal API terms say a key is for its owner's own tools and shouldn't be shared.
  Everyone here has agreed to that risk; keys are 30-day and read-only, and the job makes
  about 6–9 requests an hour.
- Scoring, for the curious: one vertical metre costs about g/η ≈ 9.81/0.25 ≈ 39 J/kg,
  and a flat metre costs about 3.8 J/kg (Minetti et al., *J. Appl. Physiol.* 93, 1039,
  2002). So 100 m up ≈ 1 km flat.
