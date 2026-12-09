"""Regression tests for the December 2026 audit: each one failed before its fix."""

import json
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import sync
from scoring import (
    Config,
    Runner,
    UnrecognisedActivity,
    dedupe,
    judge,
    load_config,
    load_manual_runs,
    load_reviews,
    parse_garmin_activity,
    standings,
)

TZ = ZoneInfo("Europe/London")
HEADER = "runner,date,time,distance_km,ascent_m,note\n"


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
        count_types=frozenset({"running", "trail_running"}),
        runners=(Runner("Ben", "K_BEN"), Runner("Amy", "K_AMY")),
    )
    base.update(over)
    return Config(**base)


def act(aid, when, km=5.0, up=10.0, kind="running", **extra):
    return {
        "activityId": aid,
        "startTimeLocal": when,
        "activityType": {"typeKey": kind},
        "distance": km * 1000,
        "elevationGain": up,
        **extra,
    }


class Fake:
    def __init__(self, items=None, fail=None):
        self.items, self.fail, self.closed, self.calls = items or [], fail, False, 0

    def search_activities(self, *, start, limit, start_date, end_date):
        self.calls += 1
        if self.fail:
            raise self.fail
        return self.items[start : start + limit]

    def close(self):
        self.closed = True


def do_sync(tmp_path, source, runner=0, c=None, **kw):
    c = c or cfg()
    return sync.sync_runner(c.runners[runner], c, make_source=lambda k, d: source, data_dir=tmp_path, **kw)


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("K_BEN", "key-ben")
    monkeypatch.setenv("K_AMY", "key-amy")
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)


# ---- config


@pytest.mark.parametrize(
    "over",
    [
        dict(metres_climb_per_bonus_km=0.0),
        dict(min_distance_km=0.0),
        dict(metres_descent_per_bonus_km=-5.0),
        dict(flag_above_climb_m_per_km=0.0),
        dict(timezone="Europe/Londn"),
        dict(runners=()),
    ],
)
def test_bad_config_fails_at_load_not_mid_render(over):
    with pytest.raises(Exception):
        cfg(**over)


def test_count_types_must_be_a_list(tmp_path):
    raw = json.loads((Path(__file__).parent.parent / "config.json").read_text())
    raw["count_types"] = "running"
    p = tmp_path / "config.json"
    p.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="list"):
        load_config(p)


def test_descent_zero_still_means_off(tmp_path):
    raw = json.loads((Path(__file__).parent.parent / "config.json").read_text())
    raw["metres_descent_per_bonus_km"] = 0
    p = tmp_path / "config.json"
    p.write_text(json.dumps(raw))
    assert load_config(p).metres_descent_per_bonus_km is None


# ---- Garmin parsing


def test_runner_abroad_is_judged_on_uk_time():
    # 20:00 in New York on 1 Jan is 01:00 on 2 Jan in the UK: after the finish.
    item = act(1, "2027-01-01 20:00:00", startTimeGMT="2027-01-02 01:00:00")
    run = parse_garmin_activity(item, "Ben", TZ)
    assert run.start_local == datetime(2027, 1, 2, 1, 0)
    assert judge(run, cfg(), {}).status == "excluded"


@pytest.mark.parametrize("stamp", ["2026-12-15 08:00:00 GMT", "2026-12-15T08:00:00.0Z", "2026-12-15T08:00:00+00:00"])
def test_time_formats(stamp):
    item = act(1, "ignored", startTimeGMT=stamp)
    assert parse_garmin_activity(item, "Ben", TZ).start_local == datetime(2026, 12, 15, 8, 0)


@pytest.mark.parametrize("field,value", [("distance", "N/A"), ("elevationGain", {"v": 1}), ("distance", float("nan"))])
def test_bad_numbers_are_unrecognised_and_never_quoted(field, value):
    item = act(1, "2026-12-15 08:00:00") | {field: value}
    with pytest.raises(UnrecognisedActivity) as e:
        parse_garmin_activity(item, "Ben", TZ)
    assert "N/A" not in str(e.value)


# ---- CSV inputs


def test_csv_with_excel_bom_and_padded_headers(tmp_path):
    m = tmp_path / "manual_runs.csv"
    m.write_text("runner, date, time ,distance_km,ascent_m,note\nBen, 2026-12-20, 09:15,8.2,120, watch died\n", "utf-8-sig")
    runs = load_manual_runs(m, cfg())
    assert len(runs) == 1 and runs[0].note == "watch died" and runs[0].distance_km == 8.2

    rv = tmp_path / "review.csv"
    rv.write_text("activity_id,decision,note\n77,approve,ok\n", "utf-8-sig")
    assert load_reviews(rv) == {"77": "approve"}


def test_manual_ids_survive_inserted_lines_and_dedupe_repeats(tmp_path):
    m = tmp_path / "manual_runs.csv"
    hill = "Ben,2026-12-20,09:15,5,900,hill reps\n"
    m.write_text(HEADER + hill)
    before = load_manual_runs(m, cfg())[0].activity_id
    m.write_text(HEADER + "Amy,2026-12-19,,30,0,long run\n" + hill + hill)
    after = load_manual_runs(m, cfg())
    assert [r.activity_id for r in after if r.note == "hill reps"] == [before, before]
    assert len(dedupe(after)) == 2


def test_manual_csv_accepts_uk_dates_and_seconds_and_reports_true_line(tmp_path):
    m = tmp_path / "manual_runs.csv"
    m.write_text(HEADER + "Ben,20/12/2026,09:15:30,8,0,\n\nZed,2026-12-20,,5,0,\n")
    with pytest.raises(ValueError, match="line 4: unknown runner"):
        load_manual_runs(m, cfg())
    m.write_text(HEADER + "Ben,20/12/2026,09:15:30,8,0,\n")
    assert load_manual_runs(m, cfg())[0].start_local == datetime(2026, 12, 20, 9, 15, 30)


@pytest.mark.parametrize("dist,up", [("nan", "0"), ("inf", "0"), ("5", "-300"), ("five", "0")])
def test_manual_csv_rejects_impossible_numbers(tmp_path, dist, up):
    m = tmp_path / "manual_runs.csv"
    m.write_text(HEADER + f"Ben,2026-12-20,,{dist},{up},\n")
    with pytest.raises(ValueError, match="line 2"):
        load_manual_runs(m, cfg())


# ---- standings


def test_shared_rank_is_listed_by_name():
    c = cfg(runners=(Runner("Zoe", "K1"), Runner("Amy", "K2")))
    from scoring import Run

    runs = [
        Run("Zoe", "a", datetime(2026, 12, 15, 8), "running", 10.0000001, 0),  # float noise
        Run("Amy", "b", datetime(2026, 12, 15, 8), "running", 10.0, 0),
    ]
    table = standings([judge(r, c, {}) for r in runs], c)
    assert [(s.runner, s.rank) for s in table] == [("Amy", 1), ("Zoe", 1)]


# ---- sync: secrets never reach the public data file


def test_key_with_line_break_is_refused_before_any_request(tmp_path, monkeypatch):
    monkeypatch.setenv("K_BEN", "SECRETPART1\nSECRETPART2")
    source = Fake([act(1, "2026-12-15 08:00:00")])
    rec = do_sync(tmp_path, source)
    assert source.calls == 0
    assert "re-paste" in rec["last_error"]
    assert "SECRET" not in (tmp_path / "ben.json").read_text()


def test_third_party_error_text_is_never_published(tmp_path):
    class Leaky(Exception):
        pass

    rec = do_sync(tmp_path, Fake(fail=Leaky("header value: 'ApiKey SECRET123'")))
    assert rec["last_error"] == "sync failed (Leaky)"
    assert "SECRET" not in (tmp_path / "ben.json").read_text()


# ---- sync: robustness


def test_one_odd_activity_does_not_freeze_a_runners_sync(tmp_path):
    items = [act(i, "2026-12-15 08:00:00") for i in range(1, 4)]
    items.append(act(9, "2026-12-15 08:00:00") | {"distance": "N/A"})
    rec = do_sync(tmp_path, Fake(items))
    assert rec["last_error"] is None and len(rec["runs"]) == 3 and rec["skipped"] == 1


def test_strength_only_window_is_not_a_sync_error(tmp_path):
    gym = {"activityId": 5, "startTimeLocal": "2026-12-15 08:00:00", "activityType": {"typeKey": "strength_training"}}
    rec = do_sync(tmp_path, Fake([gym]))
    assert rec["last_error"] is None and rec["runs"] == []


def test_only_counted_types_are_published(tmp_path):
    items = [act(1, "2026-12-15 08:00:00"), act(2, "2026-12-15 12:00:00", kind="walking")]
    rec = do_sync(tmp_path, Fake(items))
    assert [r["type_key"] for r in rec["runs"]] == ["running"]
    assert "walking" not in (tmp_path / "ben.json").read_text()


def test_sample_is_saved_when_nothing_can_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(sync, "SAMPLE_DIR", tmp_path / "samples")
    odd = {"activityId": 9, "begin": "2026-12-15", "sport": "running", "meters": 5000}
    rec = do_sync(tmp_path, Fake([odd]), save_sample=True)
    assert "field names may differ" in rec["last_error"]
    assert (tmp_path / "samples" / "ben-activity.json").exists()


def test_empty_response_does_not_wipe_stored_runs(tmp_path):
    do_sync(tmp_path, Fake([act(1, "2026-12-15 08:00:00"), act(2, "2026-12-16 08:00:00")]))

    class Empty(Fake):
        def search_activities(self, **kw):
            return None  # what the client returns for an empty body

    rec = do_sync(tmp_path, Empty())
    assert len(rec["runs"]) == 2 and "no activities" in rec["last_error"]


def test_corrupt_data_file_does_not_stop_the_sync(tmp_path):
    (tmp_path / "ben.json").write_text("<<<<<<< HEAD\n{")
    rec = do_sync(tmp_path, Fake([act(1, "2026-12-15 08:00:00")]))
    assert rec["last_error"] is None and len(rec["runs"]) == 1
    json.loads((tmp_path / "ben.json").read_text())


def test_client_is_closed_when_the_fetch_fails(tmp_path):
    source = Fake(fail=RuntimeError("boom"))
    do_sync(tmp_path, source)
    assert source.closed


# ---- render


def test_corrupt_data_file_does_not_take_the_page_down(tmp_path):
    import render

    (tmp_path / "ben.json").write_text("<<<<<<< HEAD\n{")
    do_sync(tmp_path, Fake([act(1, "2026-12-15 08:00:00")]), runner=1)
    verdicts, table, status = render.collect(cfg(), data_dir=tmp_path, root=tmp_path)
    assert "unreadable" in status["Ben"]["last_error"]
    assert [s.runner for s in table if s.runs] == ["Amy"]


def test_final_page_warns_only_about_keys_that_died_during_the_competition():
    import render

    c = cfg()
    table = standings([], c)
    end = datetime(2027, 1, 5, 12, tzinfo=ZoneInfo("UTC"))
    during = {"Ben": {"last_error": "Garmin rejected the key", "error_since": "2026-12-31T09:00:00+00:00"},
              "Amy": {"last_error": "Garmin rejected the key", "error_since": "2027-01-03T09:00:00+00:00"}}
    html = render.build(c, [], table, during, end)
    assert "Sync problems" in html and "<b>Ben</b>" in html and "<b>Amy</b>" not in html
    after_only = {"Amy": during["Amy"], "Ben": {"runs": []}}
    assert "Sync problems" not in render.build(c, [], table, after_only, end)


def test_embedded_json_cannot_break_out_of_its_script_tag():
    import render

    c = cfg(runners=(Runner("<!--<script>", "K1"), Runner("</script><b>&", "K2")))
    html = render.build(c, [], standings([], c), {}, datetime(2026, 12, 20, 12, tzinfo=ZoneInfo("UTC")))
    blob = html.split('id="series">', 1)[1].split("</script>", 1)[0]
    assert "<" not in blob and ">" not in blob and "&" not in blob
    assert json.loads(blob)["series"][0]["name"] == "<!--<script>"


def test_csp_allows_exactly_the_page_script():
    import base64
    import hashlib

    import render

    digest = base64.b64encode(hashlib.sha256(render.JS.encode()).digest()).decode()
    html = render.build(cfg(), [], standings([], cfg()), {}, datetime(2026, 12, 20, 12, tzinfo=ZoneInfo("UTC")))
    assert f"script-src 'sha256-{digest}'" in html
    assert f"<script>{render.JS}</script>" in html  # hashed text == served text
