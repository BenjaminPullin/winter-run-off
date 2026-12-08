"""Competition rules: turn activities into km-effort scores and standings.

Score per run (ITRA km-effort):

    E = D + H_up / metres_climb_per_bonus_km  [+ H_down / metres_descent_per_bonus_km]

D in km, H in metres. With the default 100 m per bonus km, 10 km + 250 m climb = 12.5.

Nothing here talks to Garmin or the network, so it is fully unit-tested.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Runner:
    name: str
    secret: str

    @property
    def slug(self) -> str:
        return slugify(self.name)


@dataclass(frozen=True)
class Config:
    title: str
    timezone: str
    start: date  # first day that counts
    end: date  # last day that counts (inclusive, to 23:59:59)
    metres_climb_per_bonus_km: float
    metres_descent_per_bonus_km: float | None
    min_distance_km: float
    flag_above_climb_m_per_km: float
    count_types: frozenset[str]
    runners: tuple[Runner, ...]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def window_start(self) -> datetime:
        return datetime.combine(self.start, datetime.min.time())

    @property
    def window_end(self) -> datetime:
        """Exclusive end: midnight after the last day."""
        return datetime.combine(self.end + timedelta(days=1), datetime.min.time())

    @property
    def days(self) -> list[date]:
        n = (self.end - self.start).days + 1
        return [self.start + timedelta(days=i) for i in range(n)]


def load_config(path: Path = ROOT / "config.json") -> Config:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    runners = tuple(Runner(r["name"], r["secret"]) for r in raw["runners"])
    slugs = [r.slug for r in runners]
    if len(set(slugs)) != len(slugs):
        raise ValueError("Runner names must be unique (after lower-casing).")
    cfg = Config(
        title=raw.get("title", "Running competition"),
        timezone=raw.get("timezone", "Europe/London"),
        start=date.fromisoformat(raw["start"]),
        end=date.fromisoformat(raw["end"]),
        metres_climb_per_bonus_km=float(raw.get("metres_climb_per_bonus_km", 100)),
        metres_descent_per_bonus_km=(
            float(raw["metres_descent_per_bonus_km"])
            if raw.get("metres_descent_per_bonus_km")
            else None
        ),
        min_distance_km=float(raw.get("min_distance_km", 1.0)),
        flag_above_climb_m_per_km=float(raw.get("flag_above_climb_m_per_km", 150)),
        count_types=frozenset(raw["count_types"]),
        runners=runners,
    )
    if cfg.end < cfg.start:
        raise ValueError("config end date is before start date")
    return cfg


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "runner"


# --------------------------------------------------------------------------- runs


@dataclass
class Run:
    runner: str
    activity_id: str
    start_local: datetime  # naive, in the competition timezone
    type_key: str
    distance_km: float
    ascent_m: float
    descent_m: float = 0.0
    duration_s: float | None = None
    source: str = "garmin"  # "garmin" or "manual"
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["start_local"] = self.start_local.isoformat(timespec="seconds")
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "Run":
        d = dict(d)
        d["start_local"] = datetime.fromisoformat(d["start_local"])
        return cls(**d)


class UnrecognisedActivity(ValueError):
    """Raised when a Garmin activity lacks a field we need. Message lists keys only."""


def _first(raw: dict[str, Any], *paths: str) -> Any:
    """Return the first non-None value among dotted paths, e.g. 'activityType.typeKey'."""
    for p in paths:
        cur: Any = raw
        for part in p.split("."):
            if not isinstance(cur, dict) or part not in cur:
                cur = None
                break
            cur = cur[part]
        if cur is not None:
            return cur
    return None


def _parse_time(value: str) -> datetime:
    value = value.strip().replace("Z", "+00:00")
    # Garmin uses "2026-12-14 07:31:05" and sometimes "2026-12-14T07:31:05.0"
    value = value.replace(" ", "T")
    value = re.sub(r"\.\d+", "", value)
    return datetime.fromisoformat(value)


def parse_garmin_activity(raw: dict[str, Any], runner: str, tz: ZoneInfo) -> Run:
    """Normalise one item from search_activities() into a Run.

    Field names follow Garmin Connect's activity-list format (distance in metres,
    elevationGain/elevationLoss in metres, duration in seconds). Several fallbacks
    are tried so a renamed field fails loudly rather than silently scoring zero.
    """
    act_id = _first(raw, "activityId", "activityUUID", "id")
    type_key = _first(raw, "activityType.typeKey", "activityTypeDTO.typeKey", "activityType")
    distance_m = _first(raw, "distance", "distanceInMeters", "summaryDTO.distance")

    start: datetime | None = None
    local = _first(raw, "startTimeLocal", "summaryDTO.startTimeLocal")
    if isinstance(local, str):
        start = _parse_time(local)
        if start.tzinfo is not None:
            start = start.astimezone(tz).replace(tzinfo=None)
    else:
        gmt = _first(raw, "startTimeGMT", "startTimeGmt", "summaryDTO.startTimeGMT")
        if isinstance(gmt, str):
            utc = _parse_time(gmt)
            if utc.tzinfo is None:
                utc = utc.replace(tzinfo=ZoneInfo("UTC"))
            start = utc.astimezone(tz).replace(tzinfo=None)

    missing = [
        name
        for name, val in (
            ("activity id", act_id),
            ("activity type", type_key),
            ("distance", distance_m),
            ("start time", start),
        )
        if val is None
    ]
    if missing:
        raise UnrecognisedActivity(
            f"missing {', '.join(missing)}; keys present: {sorted(raw.keys())}"
        )
    if isinstance(type_key, dict):  # some shapes nest it one level deeper
        type_key = type_key.get("typeKey", "unknown")

    ascent = _first(raw, "elevationGain", "totalElevationGain", "summaryDTO.elevationGain")
    descent = _first(raw, "elevationLoss", "totalElevationLoss", "summaryDTO.elevationLoss")
    duration = _first(raw, "duration", "elapsedDuration", "summaryDTO.duration")

    assert start is not None
    return Run(
        runner=runner,
        activity_id=str(act_id),
        start_local=start,
        type_key=str(type_key),
        distance_km=float(distance_m) / 1000.0,
        ascent_m=float(ascent or 0.0),
        descent_m=float(descent or 0.0),
        duration_s=float(duration) if duration is not None else None,
    )


# --------------------------------------------------------------------------- manual inputs


def load_manual_runs(path: Path, cfg: Config) -> list[Run]:
    """manual_runs.csv: runner,date,time,distance_km,ascent_m,note  (time optional)."""
    if not path.exists():
        return []
    names = {r.name.lower(): r.name for r in cfg.runners}
    runs: list[Run] = []
    with path.open(newline="", encoding="utf-8") as fh:
        for i, row in enumerate(csv.DictReader(fh), start=2):
            if not (row.get("runner") or "").strip():
                continue
            name = names.get(row["runner"].strip().lower())
            if name is None:
                raise ValueError(f"{path.name} line {i}: unknown runner {row['runner']!r}")
            day = date.fromisoformat(row["date"].strip())
            t = (row.get("time") or "12:00").strip() or "12:00"
            start = datetime.combine(day, datetime.strptime(t, "%H:%M").time())
            runs.append(
                Run(
                    runner=name,
                    activity_id=f"manual-{i}",
                    start_local=start,
                    type_key="running",
                    distance_km=float(row["distance_km"]),
                    ascent_m=float(row.get("ascent_m") or 0),
                    source="manual",
                    note=(row.get("note") or "").strip(),
                )
            )
    return runs


def load_reviews(path: Path) -> dict[str, str]:
    """review.csv: activity_id,decision,note  with decision 'approve' or 'exclude'."""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for i, row in enumerate(csv.DictReader(fh), start=2):
            aid = (row.get("activity_id") or "").strip()
            if not aid:
                continue
            decision = (row.get("decision") or "").strip().lower()
            if decision not in {"approve", "exclude"}:
                raise ValueError(f"{path.name} line {i}: decision must be approve or exclude")
            out[aid] = decision
    return out


# --------------------------------------------------------------------------- rules


COUNTED = "counted"
FLAGGED = "flagged"  # awaiting review: scores nothing until approved


@dataclass
class Verdict:
    run: Run
    status: str  # counted | flagged | excluded
    reason: str = ""
    effort: float = 0.0


def km_effort(run: Run, cfg: Config) -> float:
    e = run.distance_km + run.ascent_m / cfg.metres_climb_per_bonus_km
    if cfg.metres_descent_per_bonus_km:
        e += run.descent_m / cfg.metres_descent_per_bonus_km
    return e


def judge(run: Run, cfg: Config, reviews: dict[str, str]) -> Verdict:
    if not (cfg.window_start <= run.start_local < cfg.window_end):
        return Verdict(run, "excluded", "outside competition dates")
    if run.source != "manual" and run.type_key not in cfg.count_types:
        return Verdict(run, "excluded", f"activity type '{run.type_key}' doesn't count")
    if run.distance_km < cfg.min_distance_km:
        return Verdict(run, "excluded", f"shorter than {cfg.min_distance_km:g} km")

    decision = reviews.get(run.activity_id)
    if decision == "exclude":
        return Verdict(run, "excluded", "excluded on review")

    climb_rate = run.ascent_m / run.distance_km
    if climb_rate > cfg.flag_above_climb_m_per_km and decision != "approve":
        return Verdict(
            run,
            FLAGGED,
            f"{climb_rate:.0f} m climb per km is above the "
            f"{cfg.flag_above_climb_m_per_km:g} m/km check",
        )
    return Verdict(run, COUNTED, "approved on review" if decision else "", km_effort(run, cfg))


def dedupe(runs: Iterable[Run]) -> list[Run]:
    """Drop exact duplicates (same runner, same activity id) keeping the first."""
    seen: set[tuple[str, str]] = set()
    out = []
    for r in runs:
        k = (r.runner, r.activity_id)
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


@dataclass
class Standing:
    runner: str
    total: float = 0.0
    distance_km: float = 0.0
    ascent_m: float = 0.0
    runs: int = 0
    rank: int = 0
    cumulative: list[float] = field(default_factory=list)  # one value per competition day


def standings(verdicts: list[Verdict], cfg: Config) -> list[Standing]:
    table = {r.name: Standing(r.name) for r in cfg.runners}
    daily = {r.name: [0.0] * len(cfg.days) for r in cfg.runners}
    for v in verdicts:
        if v.status != COUNTED:
            continue
        s = table[v.run.runner]
        s.total += v.effort
        s.distance_km += v.run.distance_km
        s.ascent_m += v.run.ascent_m
        s.runs += 1
        idx = (v.run.start_local.date() - cfg.start).days
        daily[v.run.runner][idx] += v.effort

    for name, s in table.items():
        acc, cum = 0.0, []
        for x in daily[name]:
            acc += x
            cum.append(acc)
        s.cumulative = cum

    ordered = sorted(table.values(), key=lambda s: (-round(s.total, 6), -s.distance_km, s.runner))
    rank = 0
    prev: tuple[float, float] | None = None
    for i, s in enumerate(ordered, start=1):
        key = (round(s.total, 6), round(s.distance_km, 6))
        if key != prev:
            rank = i
        s.rank = rank
        prev = key
    return ordered
