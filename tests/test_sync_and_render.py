"""End-to-end with a fake Garmin: sync -> data/*.json -> render -> HTML."""

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import render
import sync
from scoring import Config, Runner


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
    assert "8.3 behind" in html
    assert html.count("<tr>") == 1 + 3  # header + 3 counted runs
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
