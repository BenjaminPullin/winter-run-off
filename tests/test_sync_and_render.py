"""End-to-end with a fake Garmin: sync -> data/*.json -> render -> HTML."""

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import render
import sync
from scoring import Config, Run, Runner, judge, standings


def cfg() -> Config:
    return Config(
        title="Winter Run-Off",
        timezone="Europe/London",
        start=date(2026, 12, 14),
        end=date(2027, 1, 1),
        metres_climb_per_bonus_km=100.0,
        metres_descent_per_bonus_km=None,
        min_distance_km=1.0,
        flag_above_climb_m_per_km=150.0,
        count_types=frozenset({"running", "trail_running"}),
        runners=(Runner("Ben", "K_BEN"), Runner("Amy", "K_AMY")),
    )


def act(aid, when, km, up, kind="running"):
    return {
        "activityId": aid,
        "startTimeLocal": when,
        "activityType": {"typeKey": kind},
        "distance": km * 1000,
        "elevationGain": up,
        "duration": 3000,
    }


class FakeGarmin:
    def __init__(self, items, fail=None):
        self.items, self.fail, self.calls = items, fail, []

    def search_activities(self, *, start, limit, start_date, end_date):
        self.calls.append((start, limit, start_date, end_date))
        if self.fail:
            raise self.fail
        return self.items[start : start + limit]


class HttpErr(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_sync_paginates_and_pads_dates(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    items = [act(i, "2026-12-15 08:00:00", 5, 10) for i in range(1, 151)]  # 150 -> 2 pages
    fake = FakeGarmin(items)
    rec = sync.sync_runner(cfg().runners[0], cfg(), make_source=lambda k, d: fake, data_dir=tmp_path)
    assert len(rec["runs"]) == 150
    assert [c[0] for c in fake.calls] == [0, 100]
    assert fake.calls[0][2:] == ("2026-12-13", "2027-01-02")


def test_failed_sync_keeps_previous_runs_and_records_error(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    good = FakeGarmin([act(1, "2026-12-15 08:00:00", 10, 100)])
    sync.sync_runner(cfg().runners[0], cfg(), make_source=lambda k, d: good, data_dir=tmp_path)

    bad = FakeGarmin([], fail=HttpErr(401))
    rec = sync.sync_runner(cfg().runners[0], cfg(), make_source=lambda k, d: bad, data_dir=tmp_path)
    assert len(rec["runs"]) == 1
    assert "rejected the key" in rec["last_error"]
    assert len(bad.calls) == 1  # 401 is not retried


def test_rate_limit_is_retried(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)

    class Flaky(FakeGarmin):
        def search_activities(self, **kw):
            self.calls.append(kw)
            if len(self.calls) < 3:
                raise HttpErr(429)
            return self.items

    f = Flaky([act(1, "2026-12-15 08:00:00", 10, 100)])
    rec = sync.sync_runner(cfg().runners[0], cfg(), make_source=lambda k, d: f, data_dir=tmp_path)
    assert rec["last_error"] is None and len(rec["runs"]) == 1


def test_missing_key_is_an_error_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.delenv("K_AMY", raising=False)
    rec = sync.sync_runner(cfg().runners[1], cfg(), make_source=lambda k, d: None, data_dir=tmp_path)
    assert "K_AMY" in rec["last_error"]


def test_saved_data_holds_no_location_or_names(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    item = act(1, "2026-12-15 08:00:00", 10, 100) | {
        "startLatitude": 50.61,
        "startLongitude": -3.41,
        "activityName": "Home loop",
    }
    sync.sync_runner(cfg().runners[0], cfg(), make_source=lambda k, d: FakeGarmin([item]), data_dir=tmp_path)
    text = (tmp_path / "ben.json").read_text()
    assert "50.61" not in text and "Home loop" not in text


def test_render_end_to_end(tmp_path, monkeypatch):
    c = cfg()
    monkeypatch.setenv("K_BEN", "k")
    monkeypatch.setenv("K_AMY", "k")
    ben = [act(1, "2026-12-14 07:00:00", 10, 250), act(2, "2026-12-16 07:00:00", 8, 40, "trail_running")]
    amy = [
        act(3, "2026-12-15 18:00:00", 12, 60),
        act(4, "2026-12-15 19:00:00", 5, 0, "treadmill_running"),  # excluded
        act(5, "2026-12-16 06:00:00", 4, 900),  # flagged
    ]
    sync.sync_runner(c.runners[0], c, make_source=lambda k, d: FakeGarmin(ben), data_dir=tmp_path)
    sync.sync_runner(c.runners[1], c, make_source=lambda k, d: FakeGarmin(amy), data_dir=tmp_path)

    verdicts, table, status = render.collect(c, data_dir=tmp_path, root=tmp_path)
    assert [(s.runner, round(s.total, 1)) for s in table] == [("Ben", 20.9), ("Amy", 12.6)]

    now = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)
    html = render.build(c, verdicts, table, status, now)
    assert "Day 3 of 19" in html
    assert "Waiting for a check" in html
    assert "8.3 behind Ben" in html and "Leads by 8.3" in html
    assert len(re.findall(r'<tr data-r="\d+"(?: class="has-note")?>', html)) == 3  # 3 counted runs
    assert '<time datetime="2026-12-16T21:00:00+00:00" data-rel' in html  # JS makes it "x min ago"
    data = json.loads(render.runs_json(c, verdicts, table, now))
    assert data["standings"][0]["runner"] == "Ben"


def test_render_before_start_and_after_end():
    c = cfg()
    table = render.standings([], c)
    before = render.build(c, [], table, {}, datetime(2026, 12, 10, 12, tzinfo=timezone.utc))
    assert "4 days to go" in before and "fills in once" in before
    after = render.build(c, [], table, {}, datetime(2027, 1, 3, 12, tzinfo=timezone.utc))
    assert "Final result" in after


def test_nice_ceiling():
    assert render.nice_ceiling(0) == 10
    assert render.nice_ceiling(37) == 40
    assert render.nice_ceiling(115) == 160
    assert render.nice_ceiling(2500) == 3000


# ----------------------------------------------------------------------------- page details


def scored(c: Config, runs: list[Run], reviews: dict | None = None):
    verdicts = [judge(r, c, reviews or {}) for r in runs]
    return verdicts, standings(verdicts, c)


def run(runner, day, km, up=0.0, aid=None, **kw):
    start = datetime(2026, 12, day, 8, 0)
    return Run(runner, aid or f"{runner}-{day}-{km}", start, "running", km, up, **kw)


LIVE = datetime(2026, 12, 16, 21, 0, tzinfo=timezone.utc)


def test_tiny_gaps_and_ties_never_read_zero_behind():
    c = cfg()
    verdicts, table = scored(c, [run("Ben", 14, 10.03), run("Amy", 14, 10.0)])
    html = render.build(c, verdicts, table, {}, LIVE)
    assert "&lt;0.1 behind Ben" in html and "0.0 behind" not in html

    verdicts, table = scored(c, [run("Ben", 14, 10.0), run("Amy", 15, 10.0)])
    html = render.build(c, verdicts, table, {}, LIVE)
    assert "Joint lead" in html and "Level with Amy" in html and "behind Amy" not in html


def test_before_start_shows_countdown_and_key_status_not_ranks():
    c = cfg()
    synced = {"Ben": {"fetched_at": "2026-12-10T11:17:00+00:00", "last_error": None}}
    html = render.build(c, [], render.standings([], c), synced, datetime(2026, 12, 10, 12, tzinfo=timezone.utc))
    assert "4 days to go" in html
    assert html.count('<span class="rank">–</span>') == 2  # nobody is "1st" on zero
    assert "Garmin linked" in html and "Not linked yet" in html
    assert "km-effort</small>" not in html and 'class="bar"' not in html


def test_final_result_names_the_winner():
    c = cfg()
    verdicts, table = scored(c, [run("Ben", 14, 10.0), run("Amy", 20, 12.5, 100)])
    html = render.build(c, verdicts, table, {}, datetime(2027, 1, 3, 12, tzinfo=timezone.utc))
    assert "Final result" in html and "Amy wins" in html and "Won by 3.5" in html
    assert "3.5 ahead of Ben" in html and "Sync problems" not in html


def test_runs_table_shows_notes_bests_and_filter_buttons():
    c = cfg()
    runs = [
        run("Ben", 14, 10.0, 50),
        run("Ben", 15, 6.0, 200),
        run("Amy", 15, 8.0, 0, aid="manual-2", source="manual", note="watch died"),
    ]
    html = render.build(c, *scored(c, runs), {}, LIVE)
    assert '<tr data-r="1" class="note"><td colspan="5">Added by hand: watch died</td></tr>' in html
    assert "Ben’s longest run" in html and "Ben’s biggest climb" in html
    assert "Amy’s longest run" not in html  # one run is not a personal best
    assert '<div class="chips" role="group" aria-label="Show runs by" hidden>' in html  # JS reveals it


def test_names_are_escaped_everywhere():
    c = Config(**{**cfg().__dict__, "runners": (Runner("<b>Amy</b></script>", "K"), Runner("Ben", "K2"))})
    verdicts, table = scored(c, [run("<b>Amy</b></script>", 14, 5.0), run("Ben", 14, 4.0)])
    html = render.build(c, verdicts, table, {}, LIVE)
    data = html.split('<script type="application/json" id="series">')[1].split("</script>")[0]
    assert "</" not in data and json.loads(data)["series"][0]["name"] == "<b>Amy</b></script>"
    page = html.replace(data, "")  # inside the JSON block "<b>" is inert text; elsewhere it must be escaped
    assert "<b>Amy" not in page and "&lt;b&gt;Amy&lt;/b&gt;" in page


def test_page_is_self_contained_and_previews_nicely():
    c = cfg()
    verdicts, table = scored(c, [run("Ben", 14, 10.0), run("Amy", 15, 8.0)])
    html = render.build(c, verdicts, table, {}, LIVE)
    assert not re.search(r'(src|href)="(https?:)?//|@import|url\(', html)
    assert 'rel="icon" href="data:image/svg+xml,' in html
    assert html.count('name="theme-color"') == 2
    assert '<meta property="og:description" content="Day 3 of 19: Ben leads with 10.0 km-effort, 2.0 ahead of Amy.">' in html


def test_end_labels_are_spread_apart_and_stay_on_the_chart():
    ys = render.spread([50, 51, 52, 300], gap=15, lo=20, hi=200)
    assert all(b - a >= 14.9 for a, b in zip(ys, ys[1:]))
    assert ys[0] < 50 < ys[2] and ys[-1] == 200  # spread around the lines; clamped to the plot
    # near the end the right margin grows so the labels fit; early on the plot uses the width
    assert render.right_margin(360, 40, 19, 18, label_w=90) >= 90
    assert render.right_margin(360, 40, 19, 2, label_w=90) == 20


# --- The finish: last day is 31 Dec, final sync at midnight, then frozen ---------------

def nye_cfg() -> Config:
    import dataclasses
    return dataclasses.replace(cfg(), end=date(2026, 12, 31))


@pytest.mark.parametrize(
    "when, over",
    [
        (datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc), False),
        (datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc), True),
        (datetime(2027, 1, 1, 0, 17, tzinfo=timezone.utc), True),
    ],
)
def test_is_over_at_midnight_uk(when, over):
    assert sync.is_over(nye_cfg(), when) is over


def test_new_years_day_run_does_not_count():
    c = nye_cfg()
    assert c.window_end == datetime(2027, 1, 1, 0, 0)
    last = judge(Run("Ben", "1", datetime(2026, 12, 31, 23, 59), "running", 5.0, 50, 0, 1800), c, {})
    late = judge(Run("Ben", "2", datetime(2027, 1, 1, 0, 0), "running", 5.0, 50, 0, 1800), c, {})
    assert last.status == "counted"
    assert (late.status, late.reason) == ("excluded", "outside competition dates")


def _main_calls(monkeypatch, argv, now, data_dir=None):
    called = []
    monkeypatch.setattr(sync, "load_config", nye_cfg)
    monkeypatch.setattr(sync, "sync_runner", lambda r, c, **k: called.append(r.name) or {"last_error": None})
    if data_dir is not None:
        monkeypatch.setattr(sync, "DATA_DIR", data_dir)
    assert sync.main(argv, now=now) == 0
    return called


def _saved(data_dir, name, fetched_at):
    data_dir.mkdir(exist_ok=True)
    (data_dir / f"{name.lower()}.json").write_text(json.dumps({"runner": name, "fetched_at": fetched_at}))


def test_hourly_sync_frozen_after_finish(tmp_path, monkeypatch):
    _saved(tmp_path, "Ben", "2027-01-01T00:04:00+00:00")
    _saved(tmp_path, "Amy", "2027-01-01T00:04:01+00:00")
    after = datetime(2027, 1, 1, 1, 17, tzinfo=timezone.utc)
    assert _main_calls(monkeypatch, ["--scheduled"], after, tmp_path) == []


def test_dropped_midnight_sync_is_made_up_by_next_hourly_run(tmp_path, monkeypatch):
    # GitHub skipped the midnight run: the last pull was on the evening of the 31st.
    _saved(tmp_path, "Ben", "2026-12-31T19:41:00+00:00")
    _saved(tmp_path, "Amy", "2027-01-01T00:04:00+00:00")  # Amy was pulled after midnight
    after = datetime(2027, 1, 1, 9, 17, tzinfo=timezone.utc)
    assert _main_calls(monkeypatch, ["--scheduled"], after, tmp_path) == ["Ben"]
    # unreadable or missing data counts as not pulled yet
    (tmp_path / "amy.json").write_text("<<<<<<< merge conflict")
    assert _main_calls(monkeypatch, ["--scheduled"], after, tmp_path) == ["Ben", "Amy"]


def test_first_pull_after_finish_is_saved_even_if_nothing_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    c = nye_cfg()
    garmin = FakeGarmin([act(1, "2026-12-31 18:00:00", 5, 10)])
    evening = datetime(2026, 12, 31, 22, 17, tzinfo=timezone.utc)
    sync.sync_runner(c.runners[0], c, lambda k, d: garmin, data_dir=tmp_path, now=evening)
    assert not sync.pulled_after_finish(c.runners[0], c, tmp_path)
    # an hour later nothing has changed, so nothing is rewritten (no hourly no-op commits)...
    sync.sync_runner(c.runners[0], c, lambda k, d: garmin, data_dir=tmp_path,
                     now=datetime(2026, 12, 31, 23, 17, tzinfo=timezone.utc))
    assert json.loads((tmp_path / "ben.json").read_text())["fetched_at"] == "2026-12-31T22:17:00+00:00"
    # ...but the first pull after midnight is saved, which freezes the result
    sync.sync_runner(c.runners[0], c, lambda k, d: garmin, data_dir=tmp_path,
                     now=datetime(2027, 1, 1, 0, 3, tzinfo=timezone.utc))
    assert sync.pulled_after_finish(c.runners[0], c, tmp_path)


def test_failed_final_pull_is_retried_next_hour(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "key")
    c = nye_cfg()
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    _saved(tmp_path, "Ben", "2026-12-31T19:41:00+00:00")
    rec = sync.sync_runner(c.runners[0], c, lambda k, d: FakeGarmin([], fail=HttpErr(503)),
                           data_dir=tmp_path, now=datetime(2027, 1, 1, 0, 3, tzinfo=timezone.utc))
    assert rec["last_error"] == "Garmin returned HTTP 503"
    assert not sync.pulled_after_finish(c.runners[0], c, tmp_path)


def test_final_and_manual_syncs_still_pull_after_finish(monkeypatch):
    after = datetime(2027, 1, 1, 0, 3, tzinfo=timezone.utc)
    assert _main_calls(monkeypatch, [], after) == ["Ben", "Amy"]


def test_hourly_sync_runs_during_competition(monkeypatch):
    during = datetime(2026, 12, 31, 22, 17, tzinfo=timezone.utc)
    assert _main_calls(monkeypatch, ["--scheduled"], during) == ["Ben", "Amy"]


def test_page_crowns_winner_after_midnight():
    c = nye_cfg()
    runs = [Run("Ben", "1", datetime(2026, 12, 20, 9), "running", 10.0, 100, 0, 3600),
            Run("Amy", "2", datetime(2026, 12, 21, 9), "running", 5.0, 0, 0, 1800)]
    verdicts = [judge(r, c, {}) for r in runs]
    table = standings(verdicts, c)
    before = render.build(c, verdicts, table, {}, datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc))
    after = render.build(c, verdicts, table, {}, datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc))
    assert "Ben wins" not in before
    assert "Ben wins" in after and "Final result" in after
