"""Preview the leaderboard with made-up runs, no Garmin keys needed.

    python demo.py            -> site/index.html as it might look on 22 Dec
"""

import random
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import render
from scoring import load_config
from sync import sync_runner


class FakeGarmin:
    def __init__(self, items):
        self.items = items

    def search_activities(self, *, start, limit, start_date, end_date):
        return self.items[start : start + limit]


def fake_runs(seed: int, cfg, through_days: int, km=(5, 12), climb_per_km=(5, 40), p=0.6):
    rng = random.Random(seed)
    items = []
    for i in range(through_days):
        if rng.random() > p:
            continue
        d = cfg.start + timedelta(days=i)
        dist = rng.uniform(*km)
        items.append(
            {
                "activityId": seed * 1000 + i,
                "startTimeLocal": f"{d.isoformat()} {rng.randint(6, 19):02d}:{rng.randint(0, 59):02d}:00",
                "activityType": {"typeKey": rng.choice(["running", "running", "trail_running"])},
                "distance": dist * 1000,
                "elevationGain": dist * rng.uniform(*climb_per_km),
                "duration": dist * 330,
            }
        )
    return items


def main():
    cfg = load_config()
    now = datetime.combine(cfg.start + timedelta(days=8), datetime.min.time()).replace(
        hour=20, tzinfo=timezone.utc
    )
    profiles = [  # a road runner, a hill runner, a consistent short-distance runner
        dict(km=(6, 14), climb_per_km=(3, 15), p=0.55),
        dict(km=(5, 11), climb_per_km=(25, 60), p=0.5),
        dict(km=(4, 7), climb_per_km=(5, 20), p=0.85),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp)
        import os

        for i, r in enumerate(cfg.runners):
            os.environ.setdefault(r.secret, "demo")
            items = fake_runs(i + 1, cfg, 9, **profiles[i % 3])
            if i == 0 and items:  # an implausible climb, to show the "Waiting for a check" box
                items.append(dict(items[-1], activityId=999_999, elevationGain=items[-1]["distance"] * 0.2))
            sync_runner(r, cfg, make_source=lambda k, d, it=items: FakeGarmin(it), data_dir=data, now=now)
        # a run added by hand, to show how notes look
        (data / "manual_runs.csv").write_text(
            "runner,date,time,distance_km,ascent_m,note\n"
            f"{cfg.runners[-1].name},{cfg.start + timedelta(days=3)},07:30,6.4,85,watch died\n",
            "utf-8",
        )
        verdicts, table, status = render.collect(cfg, data_dir=data, root=Path(tmp))
    render.SITE_DIR.mkdir(exist_ok=True)
    out = render.SITE_DIR / "index.html"
    out.write_text(render.build(cfg, verdicts, table, status, now), "utf-8")
    print(f"Demo page: {out}")


if __name__ == "__main__":
    main()
