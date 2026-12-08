from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scoring import (
    COUNTED,
    FLAGGED,
    Config,
    Run,
    Runner,
    UnrecognisedActivity,
    judge,
    km_effort,
    load_manual_runs,
    load_reviews,
    parse_garmin_activity,
    standings,
)

TZ = ZoneInfo("Europe/London")


def cfg(**over) -> Config:
    base = dict(
        title="T",
        timezone="Europe/London",
        start=date(2026, 12, 14),
        end=date(2027, 1, 1),
        metres_climb_per_bonus_km=100.0,
        metres_descent_per_bonus_km=None,
        min_distance_km=1.0,
        flag_above_climb_m_per_km=150.0,
        count_types=frozenset({"running", "trail_running", "street_running", "track_running", "ultra_run"}),
        runners=(Runner("Ben", "K1"), Runner("Amy", "K2"), Runner("Cal", "K3")),
    )
    base.update(over)
    return Config(**base)


def run(runner="Ben", when="2026-12-15T07:00:00", km=10.0, up=250.0, kind="running", aid="1", **kw) -> Run:
    return Run(runner, aid, datetime.fromisoformat(when), kind, km, up, **kw)


# ---- the formula


def test_km_effort_worked_example():
    assert km_effort(run(km=10, up=250), cfg()) == pytest.approx(12.5)


def test_flat_run_scores_its_distance():
    assert km_effort(run(km=5, up=0), cfg()) == pytest.approx(5.0)


def test_descent_bonus_only_when_enabled():
    r = run(km=10, up=300, descent_m=600)
    assert km_effort(r, cfg()) == pytest.approx(13.0)
    assert km_effort(r, cfg(metres_descent_per_bonus_km=300.0)) == pytest.approx(15.0)


# ---- what counts


@pytest.mark.parametrize(
    "when,ok",
    [
        ("2026-12-13T23:59:59", False),  # Sunday night before
        ("2026-12-14T00:00:00", True),  # first second
        ("2027-01-01T23:59:59", True),  # last second of New Year's Day
        ("2027-01-02T00:00:00", False),
    ],
)
def test_window_edges(when, ok):
    assert (judge(run(when=when), cfg(), {}).status == COUNTED) is ok


@pytest.mark.parametrize("kind", ["treadmill_running", "indoor_running", "walking", "cycling", "hiking"])
def test_excluded_types(kind):
    v = judge(run(kind=kind), cfg(), {})
    assert v.status == "excluded" and "type" in v.reason


def test_trail_running_counts():
    assert judge(run(kind="trail_running"), cfg(), {}).status == COUNTED


def test_minimum_distance():
    assert judge(run(km=0.99, up=0), cfg(), {}).status == "excluded"
    assert judge(run(km=1.0, up=0), cfg(), {}).status == COUNTED


def test_steep_run_is_flagged_and_scores_nothing_until_approved():
    steep = run(km=5, up=900, aid="77")  # 180 m/km
    v = judge(steep, cfg(), {})
    assert v.status == FLAGGED and v.effort == 0
    v2 = judge(steep, cfg(), {"77": "approve"})
    assert v2.status == COUNTED and v2.effort == pytest.approx(14.0)


def test_review_can_exclude_any_run():
    assert judge(run(aid="9"), cfg(), {"9": "exclude"}).status == "excluded"


def test_manual_runs_count_regardless_of_type():
    m = run(kind="running", source="manual")
    assert judge(m, cfg(), {}).status == COUNTED


# ---- standings


def test_standings_order_ties_and_cumulative():
    c = cfg()
    verdicts = [
        judge(run("Ben", "2026-12-14T08:00:00", 10, 100, aid="a"), c, {}),  # 11
        judge(run("Ben", "2026-12-16T08:00:00", 5, 0, aid="b"), c, {}),  # 5 -> 16
        judge(run("Amy", "2026-12-15T08:00:00", 12, 400, aid="c"), c, {}),  # 16, more distance
        judge(run("Cal", "2026-12-15T08:00:00", 3, 0, kind="cycling", aid="d"), c, {}),  # excluded
    ]
    table = standings(verdicts, c)
    # Both on 16 km-effort; Ben ran 15 km to Amy's 12, so the tie-break puts Ben first.
    assert [s.runner for s in table] == ["Ben", "Amy", "Cal"]
    ben = next(s for s in table if s.runner == "Ben")
    amy = next(s for s in table if s.runner == "Amy")
    assert ben.total == pytest.approx(16) and amy.total == pytest.approx(16)
    assert ben.cumulative[:3] == pytest.approx([11, 11, 16])
    assert len(ben.cumulative) == 19


def test_tie_break_is_more_distance():
    c = cfg()
    verdicts = [
        judge(run("Ben", km=15, up=100, aid="a"), c, {}),  # 16 from 15 km
        judge(run("Amy", km=12, up=400, aid="b"), c, {}),  # 16 from 12 km
    ]
    table = standings(verdicts, c)
    assert [s.runner for s in table][:2] == ["Ben", "Amy"]
    assert [s.rank for s in table][:2] == [1, 2]


def test_exact_tie_shares_rank():
    c = cfg()
    verdicts = [judge(run("Ben", aid="a"), c, {}), judge(run("Amy", aid="b"), c, {})]
    table = standings(verdicts, c)
    assert [s.rank for s in table] == [1, 1, 3]


# ---- Garmin parsing


GARMIN_ITEM = {
    "activityId": 17123456789,
    "activityName": "Exmouth Running",
    "startTimeLocal": "2026-12-14 07:31:05",
    "startTimeGMT": "2026-12-14 07:31:05",
    "activityType": {"typeId": 1, "typeKey": "running", "parentTypeId": 17},
    "distance": 10234.5,
    "duration": 2950.2,
    "elevationGain": 187.0,
    "elevationLoss": 190.0,
    "startLatitude": 50.6,
    "startLongitude": -3.4,
}


def test_parse_garmin_activity_units():
    r = parse_garmin_activity(GARMIN_ITEM, "Ben", TZ)
    assert r.activity_id == "17123456789"
    assert r.distance_km == pytest.approx(10.2345)
    assert r.ascent_m == 187.0 and r.descent_m == 190.0
    assert r.start_local == datetime(2026, 12, 14, 7, 31, 5)
    assert r.type_key == "running"
    # nothing location-like survives normalisation
    assert "lat" not in str(r.to_json()).lower()


def test_parse_uses_gmt_when_local_missing_and_converts_bst():
    item = {k: v for k, v in GARMIN_ITEM.items() if k != "startTimeLocal"}
    item["startTimeGMT"] = "2026-07-01 06:00:00"
    assert parse_garmin_activity(item, "Ben", TZ).start_local == datetime(2026, 7, 1, 7, 0, 0)


def test_missing_elevation_means_zero_climb():
    item = {k: v for k, v in GARMIN_ITEM.items() if k != "elevationGain"}
    assert parse_garmin_activity(item, "Ben", TZ).ascent_m == 0.0


def test_unrecognised_activity_names_keys_not_values():
    with pytest.raises(UnrecognisedActivity) as e:
        parse_garmin_activity({"foo": "secret-ish"}, "Ben", TZ)
    assert "foo" in str(e.value) and "secret-ish" not in str(e.value)


# ---- CSV inputs


def test_manual_and_review_csv(tmp_path: Path):
    m = tmp_path / "manual_runs.csv"
    m.write_text(
        "runner,date,time,distance_km,ascent_m,note\nben,2026-12-20,09:15,8.2,120,watch died\n\n", "utf-8"
    )
    runs = load_manual_runs(m, cfg())
    assert len(runs) == 1 and runs[0].runner == "Ben" and runs[0].source == "manual"
    assert runs[0].start_local == datetime(2026, 12, 20, 9, 15)

    rv = tmp_path / "review.csv"
    rv.write_text("activity_id,decision,note\n77,Approve,checked route\n", "utf-8")
    assert load_reviews(rv) == {"77": "approve"}


def test_manual_csv_rejects_unknown_runner(tmp_path: Path):
    m = tmp_path / "manual_runs.csv"
    m.write_text("runner,date,time,distance_km,ascent_m,note\nZed,2026-12-20,,5,0,\n", "utf-8")
    with pytest.raises(ValueError, match="unknown runner"):
        load_manual_runs(m, cfg())
