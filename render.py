"""Build the static leaderboard: site/index.html and site/runs.json.

Usage:  python render.py            (reads config.json, data/*.json, manual_runs.csv, review.csv)

The page is one self-contained file: inline CSS and a little inline JS (chart tooltip,
runner filter, "updated 5 min ago"). No external fonts, scripts, images or trackers, and
everything still reads with JS off.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from collections import Counter
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from scoring import (
    COUNTED,
    FLAGGED,
    ROOT,
    Config,
    Run,
    Standing,
    Verdict,
    dedupe,
    judge,
    load_config,
    load_manual_runs,
    load_reviews,
    standings,
)

SITE_DIR = ROOT / "site"
DATA_DIR = ROOT / "data"

# Categorical slots, assigned in config order (colour follows the runner, never the rank).
LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]

# Tab icon: a rising line on a dark tile, inlined so the page makes no extra requests.
ICON = "data:image/svg+xml," + quote(
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='8' fill='#191919'/>"
    "<path d='M7 23l6-7 5 4 7-10' fill='none' stroke='#fff' stroke-width='3.2' "
    "stroke-linecap='round' stroke-linejoin='round'/></svg>"
)


# --------------------------------------------------------------------------- data


def collect(cfg: Config, data_dir: Path = DATA_DIR, root: Path = ROOT):
    runs: list[Run] = []
    sync: dict[str, dict[str, Any]] = {}
    for r in cfg.runners:
        path = data_dir / f"{r.slug}.json"
        try:
            rec = json.loads(path.read_text("utf-8")) if path.exists() else {}
            if not isinstance(rec, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as exc:  # one bad file must not take the whole page down
            print(f"warning: {path.name} unreadable ({type(exc).__name__}); showing no runs for {r.name}")
            rec = {"last_error": "saved data unreadable; the next sync rebuilds it"}
        sync[r.name] = rec
        for d in rec.get("runs", []):
            try:
                runs.append(Run.from_json(dict(d, runner=r.name)))  # name in config wins
            except (KeyError, TypeError, ValueError):
                print(f"warning: skipped a malformed run in {path.name}")
    runs += load_manual_runs(root / "manual_runs.csv", cfg)
    reviews = load_reviews(root / "review.csv")
    verdicts = [judge(run, cfg, reviews) for run in dedupe(runs)]
    return verdicts, standings(verdicts, cfg), sync


# --------------------------------------------------------------------------- formatting


def fmt(x: float, nd: int = 1) -> str:
    return f"{x:,.{nd}f}"


def day_label(d: date) -> str:
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def when_label(dt: datetime) -> str:
    return f"{day_label(dt.date())}, {dt.strftime('%H:%M')}"


def short_when(dt: datetime) -> str:
    return f"{dt.day} {dt.strftime('%b')} {dt.strftime('%H:%M')}"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def gap_num(d: float) -> str:
    """A points gap as text; a real but tiny gap reads '<0.1', never '0.0'."""
    return "<0.1" if d < 0.05 else fmt(d)


def names_list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def phase(cfg: Config, today: date) -> tuple[str, int]:
    """('before'|'live'|'final', index of last day to plot)."""
    if today < cfg.start:
        return "before", -1
    if today > cfg.end:
        return "final", len(cfg.days) - 1
    return "live", (today - cfg.start).days


def day_gain(s: Standing, i: int) -> float:
    """km-effort a runner added on competition day i."""
    return s.cumulative[i] - (s.cumulative[i - 1] if i > 0 else 0.0)


# --------------------------------------------------------------------------- chart


def short_name(name: str, limit: int = 12) -> str:
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


def spread(ys: list[float], gap: float, lo: float, hi: float) -> list[float]:
    """Nudge sorted label positions apart until neighbours are >= gap apart, within [lo, hi].

    Overlapping neighbours are each pushed half the overlap, so a cluster of labels
    spreads around where the lines actually end instead of all sliding downwards.
    """
    out = [min(max(y, lo), hi) for y in ys]
    for _ in range(200):
        moved = False
        for i in range(len(out) - 1):
            overlap = out[i] + gap - out[i + 1]
            if overlap > 0.05:
                out[i] -= overlap / 2
                out[i + 1] += overlap / 2
                moved = True
        out = [min(max(y, lo), hi) for y in out]
        if not moved:
            break
    return out


def right_margin(W: int, L: int, n: int, last_idx: int, label_w: float) -> int:
    """Narrowest right margin that still fits the end labels drawn just right of today.

    Early on the labels sit in the empty future part of the plot, so the plot can use
    nearly the full width; near the end the margin grows to make room for them.
    """
    if last_idx < 0:
        return 20
    f = last_idx / (n - 1) if n > 1 else 0.5
    R = 20  # the last date label needs a little room
    while R < W // 3 and L + (W - L - R) * f + label_w > W:
        R += 2
    return R


def chart_svg(
    cfg: Config,
    table: list[Standing],
    last_idx: int,
    colours: dict[str, int],
    W: int = 760,
    H: int = 320,
    variant: str = "wide",
) -> str:
    n = len(cfg.days)
    labels = {s.runner: short_name(s.runner) for s in table}
    label_w = 30 + 7 * max((len(t) for t in labels.values()), default=0)
    L, T, B = 40, 20, 34
    R = right_margin(W, L, n, last_idx, label_w)
    pw, ph = W - L - R, H - T - B
    ymax_data = max((s.cumulative[last_idx] for s in table), default=0) if last_idx >= 0 else 0
    ymax = nice_ceiling(max(ymax_data, 10))
    ticks = [ymax * i / 4 for i in range(5)]
    dx = pw / (n - 1) if n > 1 else 0

    def x(i: int) -> float:
        return L + (dx * i if n > 1 else pw / 2)

    def y(v: float) -> float:
        return T + ph - ph * v / ymax

    if last_idx >= 0:
        latest = ", ".join(f"{s.runner} {fmt(s.cumulative[last_idx])}" for s in table)
        aria = (
            f"Line chart of each runner's running total of km-effort, by day. "
            f"On {day_label(cfg.days[last_idx])}: {latest}. Every day's numbers are in the Day by day table."
        )
    else:
        aria = "Chart of each runner's running total of km-effort. It fills in once the first day starts."
    parts = [
        f'<svg class="chart {variant}" viewBox="0 0 {W} {H}" role="img" aria-label="{escape(aria)}" '
        f'data-x0="{x(0):.1f}" data-dx="{dx:.3f}" data-last="{last_idx}" data-top="{T}" '
        f'data-h="{ph}" data-ymax="{ymax:g}">'
    ]
    for t in ticks if last_idx >= 0 else []:
        parts.append(
            f'<line class="grid" x1="{L}" x2="{L + pw}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
            f'<text class="tick" x="{L - 8}" y="{y(t) + 4:.1f}" text-anchor="end">{t:g}</text>'
        )
    parts.append(f'<line class="axis" x1="{L}" x2="{L + pw}" y1="{T + ph}" y2="{T + ph}"/>')
    max_labels = max(3, pw // 90)
    step = max(1, -(-n // max_labels))
    for i, d in enumerate(cfg.days):
        if (i % step == 0 and n - 1 - i >= step * 0.6) or i == n - 1:
            parts.append(
                f'<text class="tick" x="{x(i):.1f}" y="{T + ph + 20}" text-anchor="middle">'
                f"{d.day} {d.strftime('%b')}</text>"
            )
    if 0 <= last_idx < n - 1:
        parts.append(
            f'<line class="now" x1="{x(last_idx):.1f}" x2="{x(last_idx):.1f}" y1="{T}" y2="{T + ph}"/>'
            f'<text class="tick" x="{x(last_idx):.1f}" y="{T - 7}" text-anchor="middle">today</text>'
        )

    if last_idx >= 0:
        xe = x(last_idx)
        # draw in config order so overlaps are stable
        for s in sorted(table, key=lambda s: colours[s.runner]):
            c = colours[s.runner]
            pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(s.cumulative[: last_idx + 1]))
            parts.append(f'<polyline class="line s{c}" points="{pts}"/>')
            parts.append(f'<circle class="end s{c}" cx="{xe:.1f}" cy="{y(s.cumulative[last_idx]):.1f}" r="4"/>')
        # end labels, top to bottom; any nudged off its line gets a short leader line
        ends = sorted(table, key=lambda s: (-s.cumulative[last_idx], colours[s.runner]))
        line_ys = [y(s.cumulative[last_idx]) for s in ends]
        for s, y0, ly in zip(ends, line_ys, spread(line_ys, 15, T + 4, T + ph - 2)):
            c = colours[s.runner]
            if abs(ly - y0) > 2:
                parts.append(f'<path class="leader" d="M{xe + 5:.1f} {y0:.1f}L{xe + 11:.1f} {ly:.1f}"/>')
            parts.append(
                f'<text class="endlabel" x="{xe + 13:.1f}" y="{ly + 4:.1f}">'
                f'<tspan class="dot s{c}">&#9679;</tspan> {escape(labels[s.runner])}</text>'
            )
        # pointer layer: the JS maps a pointer x to the nearest day
        parts.append(f'<rect class="hit" x="{L}" y="{T}" width="{pw}" height="{ph}"/>')
        parts.append(f'<line class="cross" x1="0" x2="0" y1="{T}" y2="{T + ph}" visibility="hidden"/>')
    else:
        parts.append(
            f'<text class="empty" x="{L + pw / 2}" y="{T + ph / 2}" text-anchor="middle">'
            "The chart fills in once the first day starts</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def nice_ceiling(v: float) -> float:
    """Smallest axis top >= v*1.05 whose quarter-ticks are round numbers."""
    for top in (10, 20, 40, 60, 80, 100, 120, 160, 200, 240, 300, 400, 500, 600, 800, 1000, 1200, 1600, 2000):
        if v * 1.05 <= top:
            return top
    return float(-(-v * 1.05 // 1000) * 1000)


def day_table(cfg: Config, table: list[Standing], last_idx: int, colours: dict[str, int]) -> str:
    """The chart's numbers as a table: readable without JS, hover or sight."""
    if last_idx < 0 or not table:
        return ""
    head = "".join(
        f'<th class="num" scope="col"><span class="swatch s{colours[s.runner]}"></span>{escape(s.runner)}</th>'
        for s in table
    )
    body = []
    for i in range(last_idx, -1, -1):
        cells = []
        for s in table:
            gain = day_gain(s, i)
            added = f"<small>+{fmt(gain)}</small> " if gain >= 0.05 else ""
            cells.append(f'<td class="num">{added}{fmt(s.cumulative[i])}</td>')
        body.append(f'<tr><th scope="row">{day_label(cfg.days[i])}</th>{"".join(cells)}</tr>')
    return (
        '<details class="days"><summary>Day by day</summary>'
        '<p class="muted">Running total of km-effort, with what each runner added that day.</p>'
        f'<div class="tablewrap"><table><thead><tr><th scope="col">Day</th>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></div></details>"
    )


# --------------------------------------------------------------------------- page sections


def gap_label(table: list[Standing], i: int, ph: str) -> str:
    """HTML: how far a runner leads, or trails the runner just above them."""
    s = table[i]
    if s.total <= 0 or ph == "before":
        return ""
    if i == 0:
        nxt = table[1] if len(table) > 1 else None
        if nxt is None or nxt.total <= 0:
            return "Winner" if ph == "final" else "Leading"
        if nxt.rank == s.rank:
            return "Joint winner" if ph == "final" else "Joint lead"
        d = s.total - nxt.total
        if d < 1e-6:
            return "Ahead on distance"
        return f"{'Won' if ph == 'final' else 'Leads'} by {escape(gap_num(d))}"
    above = table[i - 1]
    who = escape(above.runner)
    if above.rank == s.rank:
        return f"Level with {who}"
    d = above.total - s.total
    if d < 1e-6:
        return f"Level with {who}, less distance"
    return f"{escape(gap_num(d))} behind {who}"


def board_rows(table: list[Standing], ph: str, last_idx: int, colours: dict[str, int], sync: dict) -> str:
    top = table[0].total if table else 0.0
    rows = []
    for i, s in enumerate(table):
        c = colours[s.runner]
        scored = s.total > 0 and ph != "before"
        medal = f" m{s.rank}" if scored and s.rank <= 3 else ""
        rank = f'<span class="rank{medal}">{s.rank if scored else "–"}</span>'
        today = ""
        if ph == "live" and day_gain(s, last_idx) >= 0.05:
            today = f'<span class="today">+{fmt(day_gain(s, last_idx))} today</span>'
        gap = gap_label(table, i, ph)
        gap_html = f'<span class="gap{" lead" if i == 0 else ""}">{gap}</span>' if gap else ""
        if s.runs:
            detail = f"{fmt(s.distance_km)} km · {s.ascent_m:,.0f} m climb · {plural(s.runs, 'run')}"
        elif ph == "before":  # what matters before the start: is their Garmin key working?
            rec = sync.get(s.runner) or {}
            if rec.get("last_error"):
                detail = "Sync problem (see above)"
            elif rec.get("fetched_at"):
                detail = "Garmin linked, ready to go"
            else:
                detail = "Not linked yet"
        else:
            detail = "No runs yet"
        score = ""
        if ph != "before":
            score = f'<span class="score"><b>{fmt(s.total)}</b> <small>km-effort</small>{gap_html}</span>'
        bar = ""  # length = share of the leader's score; left out until someone has scored
        if top > 0:
            width = f"{100 * s.total / top:.1f}%"
            bar = f'<span class="bar" aria-hidden="true"><span class="s{c}" style="width:{width}"></span></span>'
        rows.append(
            f'<li class="row">{rank}'
            f'<span class="who"><span class="swatch s{c}"></span>{escape(s.runner)}{today}</span>'
            f'{score}<span class="detail">{detail}</span>{bar}</li>'
        )
    return "".join(rows)


def hero(cfg: Config, table: list[Standing], counted: list[Verdict], ph: str, today: date,
         colours: dict[str, int]) -> str:
    """The countdown before the start, or the result once it's over; nothing while live."""
    if ph == "before":
        days_to = (cfg.start - today).days
        big = "Starts tomorrow" if days_to == 1 else f"{days_to} days to go"
        return (
            f'<section class="card hero"><p class="big">{big}</p>'
            f"<p>Every run from midnight on {day_label(cfg.start)} to the end of "
            f"{day_label(cfg.end)} (UK time) counts. Everyone starts on zero.</p></section>"
        )
    if ph != "final":
        return ""
    winners = [s for s in table if s.rank == 1 and s.total > 0]
    if not winners:
        big, line = "No runs recorded", ""
    elif len(winners) == 1:
        w = winners[0]
        big = f'<span class="swatch s{colours[w.runner]}"></span>{escape(w.runner)} wins'
        line = f"{fmt(w.total)} km-effort"
        second = table[1] if len(table) > 1 else None
        if second and second.total > 0:
            d = w.total - second.total
            line += (
                f", {escape(gap_num(d))} ahead of {escape(second.runner)}."
                if d >= 1e-6
                else f", level with {escape(second.runner)} but further on distance."
            )
        else:
            line += "."
    else:
        big = escape(names_list([s.runner for s in winners])) + " share the win"
        line = f"Level on {fmt(winners[0].total)} km-effort."
    if counted:
        km = sum(v.run.distance_km for v in counted)
        up = sum(v.run.ascent_m for v in counted)
        line += f" Altogether: {plural(len(counted), 'run')}, {fmt(km)} km and {up:,.0f} m of climb."
    return (
        f'<section class="card hero final"><p class="kicker">After {len(cfg.days)} days</p>'
        f'<p class="big">{big}</p><p>{line.strip()}</p></section>'
    )


def summary(cfg: Config, table: list[Standing], ph: str, last_idx: int) -> str:
    """One plain-text line for link previews (Open Graph) and the meta description."""
    if ph == "before":
        return (
            f"Starts {day_label(cfg.start)} {cfg.start.year}: {plural(len(cfg.runners), 'runner')}, "
            f"{len(cfg.days)} days, every run scored in km-effort."
        )
    prefix = "Final result" if ph == "final" else f"Day {last_idx + 1} of {len(cfg.days)}"
    leader = table[0] if table else None
    if not leader or leader.total <= 0:
        return f"{prefix}: no runs yet."
    second = table[1] if len(table) > 1 else None
    if second and second.rank == leader.rank:
        return f"{prefix}: {leader.runner} and {second.runner} are level on {fmt(leader.total)} km-effort."
    text = f"{prefix}: {leader.runner} {'wins' if ph == 'final' else 'leads'} with {fmt(leader.total)} km-effort"
    if second and second.total > 0 and leader.total - second.total >= 0.05:
        text += f", {fmt(leader.total - second.total)} ahead of {second.runner}"
    return text + "."


def personal_bests(counted: list[Verdict]) -> tuple[set[int], set[int]]:
    """id()s of each runner's longest run and biggest climb (only for runners with 2+ runs)."""
    by_runner: dict[str, list[Verdict]] = {}
    for v in counted:
        by_runner.setdefault(v.run.runner, []).append(v)
    longest: set[int] = set()
    climb: set[int] = set()
    for vs in by_runner.values():
        if len(vs) < 2:
            continue
        vs = vs[::-1]  # oldest first, so a tie goes to whoever set it first
        longest.add(id(max(vs, key=lambda v: v.run.distance_km)))
        top = max(vs, key=lambda v: v.run.ascent_m)
        if top.run.ascent_m > 0:
            climb.add(id(top))
    return longest, climb


def runs_card(cfg: Config, counted: list[Verdict], colours: dict[str, int]) -> str:
    if not counted:
        return '<section class="card"><h2>Runs (0)</h2><p class="muted">No runs yet.</p></section>'
    order = {r.name: i for i, r in enumerate(cfg.runners)}
    longest, climb = personal_bests(counted)

    def best(text: str, what: str, runner: str) -> str:
        return (
            f'<span class="pb" title="{escape(runner)}’s {what}">{text}'
            f'<span class="vh"> ({escape(runner)}’s {what})</span></span>'
        )

    rows = []
    for v in counted:
        r = v.run
        note = "Added by hand" if r.source == "manual" else ""
        if r.note:
            note = f"{note}: {r.note}" if note else r.note
        if v.reason:
            note = f"{note}; {v.reason}" if note else v.reason
        km, up = fmt(r.distance_km, 2), f"{r.ascent_m:,.0f}"
        if id(v) in longest:
            km = best(km, "longest run", r.runner)
        if id(v) in climb:
            up = best(up, "biggest climb", r.runner)
        attrs = f'data-r="{order[r.runner]}"'
        has_note = ' class="has-note"' if note else ""
        rows.append(
            f'<tr {attrs}{has_note}><td class="when">{short_when(r.start_local)}</td>'
            f'<td class="who2"><span class="swatch s{colours[r.runner]}"></span>{escape(r.runner)}</td>'
            f'<td class="num">{km}</td><td class="num">{up}</td><td class="num"><b>{fmt(v.effort)}</b></td></tr>'
        )
        if note:
            rows.append(f'<tr {attrs} class="note"><td colspan="5">{escape(note)}</td></tr>')

    # Filter buttons: shown by the JS only, so without JS the full table simply shows.
    counts = Counter(v.run.runner for v in counted)
    ran = [r.name for r in cfg.runners if counts[r.name]]
    chips = ""
    if len(ran) > 1:
        buttons = [
            '<button type="button" data-r="all" aria-pressed="true">'
            f'All <span class="count">{len(counted)}</span></button>'
        ]
        buttons += [
            f'<button type="button" data-r="{order[name]}" aria-pressed="false">'
            f'<span class="swatch s{colours[name]}"></span>{escape(name)} '
            f'<span class="count">{counts[name]}</span></button>'
            for name in ran
        ]
        chips = f'<div class="chips" role="group" aria-label="Show runs by" hidden>{"".join(buttons)}</div>'
    legend = (
        '<p class="legend"><span class="pb">12.3</span> each runner’s longest run and biggest climb</p>'
        if longest or climb
        else ""
    )
    return (
        f'<section class="card"><h2>Runs ({len(counted)})</h2>{chips}<div class="tablewrap">'
        '<table class="runs"><thead><tr><th scope="col">When</th><th scope="col">Runner</th>'
        '<th class="num" scope="col">km</th><th class="num" scope="col">Climb (m)</th>'
        '<th class="num" scope="col">km-effort</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div>{legend}</section>"
    )


def build(cfg: Config, verdicts: list[Verdict], table: list[Standing], sync: dict, now: datetime) -> str:
    local_now = now.astimezone(cfg.tz)
    today = local_now.date()
    ph, last_idx = phase(cfg, today)
    colours = {r.name: i % len(LIGHT) for i, r in enumerate(cfg.runners)}

    if ph == "before":
        days_to = (cfg.start - today).days
        status = f"Starts {day_label(cfg.start)}"
        progress = ""
    else:
        status = "Final result" if ph == "final" else f"Day {last_idx + 1} of {len(cfg.days)}"
        pct = 100 if ph == "final" else 100 * (last_idx + 1) / len(cfg.days)
        progress = f'<div class="progress" aria-hidden="true"><span style="width:{pct:.1f}%"></span></div>'

    # warnings about stale data
    warnings = []
    for r in cfg.runners:
        rec = sync.get(r.name) or {}
        if rec.get("last_error"):
            try:
                since = datetime.fromisoformat(rec["error_since"]).astimezone(cfg.tz)
            except (KeyError, TypeError, ValueError):
                since = None
            # After the finish, keys are deleted on purpose: only a failure that began
            # during the competition still matters, since that runner's last runs may be missing.
            if ph == "final" and (since is None or since.replace(tzinfo=None) >= cfg.window_end):
                continue
            warnings.append(
                f"<li><b>{escape(r.name)}</b>: {escape(rec['last_error'])} since "
                f"{when_label(since.replace(tzinfo=None)) if since else 'recently'}. "
                "Their runs after that may be missing.</li>"
            )
        elif not rec and ph != "final":
            warnings.append(f"<li><b>{escape(r.name)}</b>: not synced yet.</li>")
    warn_html = (
        f'<section class="card warn"><h2>Sync problems</h2><ul>{"".join(warnings)}</ul></section>'
        if warnings
        else ""
    )

    flagged = [v for v in verdicts if v.status == FLAGGED]
    counted = sorted((v for v in verdicts if v.status == COUNTED), key=lambda v: v.run.start_local, reverse=True)

    flagged_html = ""
    if flagged:
        items = "".join(
            f"<li><b>{escape(v.run.runner)}</b>, {when_label(v.run.start_local)}: "
            f"{fmt(v.run.distance_km, 2)} km with {v.run.ascent_m:,.0f} m climb. {escape(v.reason)}. "
            f'<span class="muted">Activity {escape(v.run.activity_id)}</span></li>'
            for v in flagged
        )
        flagged_html = (
            '<section class="card notice"><h2>Waiting for a check</h2>'
            "<p>These runs climb more than looks plausible, often a glitchy altimeter. "
            "They score nothing until Ben approves or excludes them in <code>review.csv</code>.</p>"
            f"<ul>{items}</ul></section>"
        )

    series_js = json.dumps(
        {
            "days": [day_label(d) for d in cfg.days],
            "series": [
                {
                    "name": s.runner,
                    "c": colours[s.runner],
                    "v": [round(v, 1) for v in s.cumulative],
                    "d": [round(day_gain(s, i), 1) for i in range(len(s.cumulative))],
                }
                for s in sorted(table, key=lambda s: colours[s.runner])
            ],
        }
    )

    climb = cfg.metres_climb_per_bonus_km
    descent_rule = (
        f" plus 1 km for every {cfg.metres_descent_per_bonus_km:g} m of descent"
        if cfg.metres_descent_per_bonus_km
        else ""
    )
    types = ", ".join(t.replace("_", " ") for t in sorted(cfg.count_types))
    board_title = {"before": "Runners", "live": "Leaderboard", "final": "Final standings"}[ph]
    chart_title = "How it unfolded" if ph == "final" else "km-effort so far"

    return PAGE.format(
        title=escape(cfg.title),
        summary=escape(summary(cfg, table, ph, last_idx)),
        icon=ICON,
        dates=f"{cfg.start.day} {cfg.start:%b %Y} – {cfg.end.day} {cfg.end:%b %Y}",
        status=escape(status),
        progress=progress,
        iso=now.astimezone(timezone.utc).isoformat(timespec="seconds"),
        stale_after="" if ph == "final" else ' data-stale-after="3"',
        updated=when_label(local_now.replace(tzinfo=None)),
        hero=hero(cfg, table, counted, ph, today, colours),
        warn=warn_html,
        board_title=board_title,
        chart_title=chart_title,
        rows=board_rows(table, ph, last_idx, colours, sync),
        chart=chart_svg(cfg, table, last_idx, colours),
        chart_narrow=chart_svg(cfg, table, last_idx, colours, W=360, H=280, variant="narrow"),
        days=day_table(cfg, table, last_idx, colours),
        flagged=flagged_html,
        runs=runs_card(cfg, counted, colours),
        climb=f"{climb:g}",
        descent_rule=descent_rule,
        types=escape(types),
        min_km=f"{cfg.min_distance_km:g}",
        # <, > and & as JSON escapes: no name can end the <script> block or open a comment in it
        series=series_js.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"),
        csp=CSP,
        css=CSS,
        js=JS,
    )


def runs_json(cfg: Config, verdicts: list[Verdict], table: list[Standing], now: datetime) -> str:
    return json.dumps(
        {
            "title": cfg.title,
            "generated_at": now.isoformat(timespec="seconds"),
            "standings": [
                {
                    "rank": s.rank,
                    "runner": s.runner,
                    "km_effort": round(s.total, 2),
                    "distance_km": round(s.distance_km, 2),
                    "ascent_m": round(s.ascent_m),
                    "runs": s.runs,
                }
                for s in table
            ],
            "runs": [
                {
                    "runner": v.run.runner,
                    "start_local": v.run.start_local.isoformat(timespec="minutes"),
                    "distance_km": round(v.run.distance_km, 3),
                    "ascent_m": round(v.run.ascent_m),
                    "km_effort": round(v.effort, 2),
                    "status": v.status,
                    "reason": v.reason,
                    "source": v.run.source,
                }
                for v in sorted(verdicts, key=lambda v: v.run.start_local)
                if v.status in (COUNTED, FLAGGED)
            ],
        },
        indent=1,
    )


def main(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    cfg = load_config()
    verdicts, table, sync = collect(cfg)
    SITE_DIR.mkdir(exist_ok=True)
    (SITE_DIR / "index.html").write_text(build(cfg, verdicts, table, sync, now), "utf-8")
    (SITE_DIR / "runs.json").write_text(runs_json(cfg, verdicts, table, now), "utf-8")
    (SITE_DIR / ".nojekyll").write_text("", "utf-8")
    print(f"Wrote {SITE_DIR / 'index.html'}: " + ", ".join(f"{s.runner} {s.total:.1f}" for s in table))
    return 0


# --------------------------------------------------------------------------- template

CSS = """
:root{color-scheme:light;--plane:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#616161;--grid:#e7e7e7;
--axis:#c2c2c2;--ring:rgba(11,11,11,.10);--chip:#f1f1f1;--warn-bg:#fff7e6;--warn-ink:#7a4b00;
--gold:#f6e5ad;--gold-ink:#574000;--silver:#e5e7eb;--silver-ink:#3d4148;--bronze:#f4dbc7;--bronze-ink:#693813;
--s0:#257de0;--s1:#f47230;--s2:#00b894;--s3:#f2a600;--s4:#ee7fac;--s5:#008a17;--s6:#6a4ce2;--s7:#ec4647}
@media screen and (prefers-color-scheme:dark){:root{color-scheme:dark;--plane:#0b0b0b;--surface:#191919;
--ink:#efefef;--ink2:#a3a3a3;--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.10);--chip:#272727;
--warn-bg:#2a2112;--warn-ink:#f3c97a;
--gold:#4a3c12;--gold-ink:#f5d67e;--silver:#36393e;--silver-ink:#dcdfe4;--bronze:#4a3020;--bronze-ink:#f0c29e;
--s0:#338ced;--s1:#e76624;--s2:#00a888;--s3:#d28e05;--s4:#e24d8b;--s5:#0aac23;--s6:#9887ef;--s7:#eb6263}}
.s0{--c:var(--s0)}.s1{--c:var(--s1)}.s2{--c:var(--s2)}.s3{--c:var(--s3)}
.s4{--c:var(--s4)}.s5{--c:var(--s5)}.s6{--c:var(--s6)}.s7{--c:var(--s7)}

*{box-sizing:border-box}
[hidden]{display:none!important}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--plane);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{max-width:880px;margin:0 auto;padding:32px 16px 48px}
a{color:inherit;text-underline-offset:2px}
:focus-visible{outline:2px solid var(--ink);outline-offset:2px;border-radius:4px}
.muted{color:var(--ink2)}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);white-space:nowrap}
code{font-size:13px}

/* header */
h1{font-size:30px;line-height:1.15;margin:0;letter-spacing:-.02em}
.sub{margin:4px 0 0;color:var(--ink2)}
.progress{height:4px;background:var(--grid);border-radius:2px;margin:16px 0 0;overflow:hidden}
.progress span{display:block;height:100%;background:var(--ink)}
.meta{display:flex;flex-wrap:wrap;justify-content:space-between;gap:2px 16px;margin:8px 0 20px;font-size:14px;color:var(--ink2)}
.meta b{color:var(--ink);font-weight:600}
.stale{color:var(--warn-ink);font-weight:600}

/* cards */
.card{background:var(--surface);border-radius:12px;box-shadow:0 0 0 1px var(--ring);padding:18px 20px;margin:0 0 16px}
.card h2{font-size:14px;margin:0 0 12px;color:var(--ink2);font-weight:600}
.card p{margin:0 0 8px}.card p:last-child{margin-bottom:0}
.hero .kicker{color:var(--ink2);font-size:14px;font-weight:600;margin:0}
.hero .big{font-size:28px;font-weight:700;line-height:1.2;letter-spacing:-.015em;margin:2px 0 6px}
.hero .big .swatch{width:14px;height:14px;margin-right:10px;vertical-align:2px}
.warn{background:var(--warn-bg);color:var(--warn-ink);box-shadow:none}.warn h2{color:inherit}
.warn ul,.notice ul{margin:0;padding-left:18px}.warn li+li,.notice li+li{margin-top:4px}
.swatch{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px;vertical-align:1px;background:var(--c)}

/* leaderboard */
ol.board{list-style:none;margin:0;padding:0}
.row{display:grid;grid-template-columns:28px 1fr auto;grid-template-areas:"rank who score" "rank detail score" "rank bar bar";
column-gap:12px;align-items:baseline;padding:14px 0;border-top:1px solid var(--grid)}
.row:first-child{border-top:0;padding-top:2px}.row:last-child{padding-bottom:4px}
.rank{grid-area:rank;align-self:start;width:28px;height:28px;margin-top:1px;border-radius:50%;display:grid;place-items:center;
font-size:14px;font-weight:700;color:var(--ink2);font-variant-numeric:tabular-nums}
.rank.m1{background:var(--gold);color:var(--gold-ink)}.rank.m2{background:var(--silver);color:var(--silver-ink)}
.rank.m3{background:var(--bronze);color:var(--bronze-ink)}
.who{grid-area:who;font-size:18px;font-weight:600;line-height:1.35}
.today{display:inline-block;font-size:12px;font-weight:600;line-height:1.6;color:var(--ink2);background:var(--chip);
border-radius:999px;padding:0 8px;margin-left:8px;vertical-align:2px;white-space:nowrap}
.score{grid-area:score;text-align:right;align-self:start;line-height:1.25}
.score b{font-size:26px;letter-spacing:-.01em}.score small{color:var(--ink2);font-size:12px}
.gap{display:block;color:var(--ink2);font-size:13px;margin-top:2px}.gap.lead{color:var(--ink);font-weight:600}
.detail{grid-area:detail;color:var(--ink2);font-size:13px}
.bar{grid-area:bar;height:6px;margin-top:10px;border-radius:3px;background:var(--grid);overflow:hidden}
.bar span{display:block;height:100%;border-radius:3px;background:var(--c)}

/* chart */
.chartwrap{position:relative}.chartwrap.narrow{display:none}
svg.chart{width:100%;height:auto;display:block;font:12px system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
touch-action:pan-y pinch-zoom;-webkit-tap-highlight-color:transparent;-webkit-user-select:none;user-select:none}
svg.chart:focus-visible{outline-offset:4px}
.grid{stroke:var(--grid)}.axis{stroke:var(--axis)}.now{stroke:var(--axis);stroke-dasharray:3 4}
.tick{fill:var(--ink2);font-variant-numeric:tabular-nums}.empty{fill:var(--ink2);font-size:14px}
.line{fill:none;stroke:var(--c);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.end,.hov{fill:var(--c);stroke:var(--surface);stroke-width:2}.dot{fill:var(--c)}
.leader{fill:none;stroke:var(--ink2);stroke-width:1}
.endlabel{fill:var(--ink);font-weight:600}
.hit{fill:transparent;cursor:crosshair}.cross{stroke:var(--ink2);stroke-width:1}
.tip{position:absolute;top:4px;left:0;z-index:1;pointer-events:none;min-width:180px;max-width:260px;padding:8px 10px;border-radius:8px;
background:var(--surface);box-shadow:0 0 0 1px var(--ring),0 4px 14px rgba(0,0,0,.14);font-size:13px;line-height:1.6}
.tip b{display:block;font-weight:600}
.tip div{display:grid;grid-template-columns:12px 1fr auto 3.2em;align-items:center;column-gap:8px}
.tip .key{height:2px;border-radius:1px;background:var(--c)}
.tip .n{color:var(--ink2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tip .g{color:var(--ink2);font-size:12px;font-variant-numeric:tabular-nums}
.tip .v{font-weight:600;text-align:right;font-variant-numeric:tabular-nums}
details.days{margin-top:12px;border-top:1px solid var(--grid);padding-top:10px}
details.days summary{cursor:pointer;color:var(--ink2);font-size:14px;font-weight:600;width:max-content}
details.days p{margin:8px 0 4px;font-size:13px}

/* tables */
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;color:var(--ink2);font-weight:600;font-size:12px;padding:6px 8px;border-bottom:1px solid var(--axis);white-space:nowrap}
td,tbody th{padding:8px;border-bottom:1px solid var(--grid);vertical-align:baseline}
tbody th{color:var(--ink);font-size:inherit;font-weight:400}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td small{color:var(--ink2);font-size:12px;margin-right:4px}
td.when,td.who2{white-space:nowrap}
tr.has-note td{border-bottom:0;padding-bottom:2px}
tr.note td{color:var(--ink2);font-size:13px;padding-top:0}
.pb{border-radius:3px;outline:1px solid var(--ink2);outline-offset:2px}
.legend{color:var(--ink2);font-size:13px;margin:12px 0 0}.legend .pb{margin:0 8px 0 3px;color:var(--ink)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.chips button{font:inherit;font-size:13px;color:var(--ink);background:var(--chip);border:0;border-radius:999px;
min-height:32px;padding:4px 12px;cursor:pointer;transition:background-color .15s,color .15s}
.chips button .swatch{width:8px;height:8px;margin-right:6px}.chips .count{color:var(--ink2);margin-left:2px}
.chips button[aria-pressed=true]{background:var(--ink);color:var(--surface)}
.chips button[aria-pressed=true] .count{color:inherit}

footer{color:var(--ink2);font-size:13px;margin-top:24px}footer p{margin:0 0 8px}

@media (max-width:560px){
main{padding:20px 12px 40px}h1{font-size:25px}.card{padding:16px 14px}.hero .big{font-size:24px}
.row{grid-template-areas:"rank who score" "rank detail detail" "rank bar bar";column-gap:10px}
.who{font-size:16px}.score b{font-size:22px}
.chartwrap.wide{display:none}.chartwrap.narrow{display:block}
table{font-size:13px}th,td,tbody th{padding:7px 4px}
.chips{gap:4px}.chips button{padding:4px 10px}
}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
@media print{
body{background:#fff}main{padding:0}.card{box-shadow:none;border:1px solid #ccc;break-inside:avoid}
.chips,.tip,.chartwrap.narrow{display:none!important}.chartwrap.wide{display:block!important}
}
"""

JS = """
(function () {
  'use strict';

  // "Updated 12 min ago" from the ISO timestamp; the absolute time stays as a tooltip.
  var stamps = document.querySelectorAll('time[data-rel]');
  function ago(ms) {
    var m = Math.round(ms / 60000), h = Math.round(m / 60);
    if (m < 1) return 'just now';
    if (m < 60) return m + ' min ago';
    if (h < 48) return h + (h === 1 ? ' hour ago' : ' hours ago');
    return Math.round(h / 24) + ' days ago';
  }
  function tick() {
    stamps.forEach(function (el) {
      var ms = Date.now() - Date.parse(el.getAttribute('datetime'));
      if (isNaN(ms)) return;
      if (!el.title) el.title = el.textContent + ' UK time';
      var limit = el.getAttribute('data-stale-after');
      var stale = !!limit && ms > limit * 3600000;
      el.textContent = ago(ms) + (stale ? ' (may be out of date)' : '');
      el.classList.toggle('stale', stale);
    });
  }
  tick();
  setInterval(tick, 60000);

  // Chart: crosshair + tooltip on hover, tap or drag; arrow keys when focused.
  var dataEl = document.getElementById('series');
  var data = dataEl && JSON.parse(dataEl.textContent);
  var NS = 'http://www.w3.org/2000/svg';
  document.querySelectorAll('.chartwrap').forEach(function (wrap) {
    var svg = wrap.querySelector('svg.chart'), tip = wrap.querySelector('.tip');
    var cross = svg && svg.querySelector('.cross');
    if (!data || !cross || !tip) return;
    function num(k) { return +svg.getAttribute('data-' + k); }
    var x0 = num('x0'), dx = num('dx'), last = num('last'), top = num('top'), h = num('h'), ymax = num('ymax');
    var cur = -1;
    var dots = data.series.map(function (s) {
      var c = document.createElementNS(NS, 'circle');
      c.setAttribute('r', 4);
      c.setAttribute('class', 'hov s' + s.c);
      c.setAttribute('visibility', 'hidden');
      svg.appendChild(c);
      return c;
    });
    function cell(cls, text) {
      var el = document.createElement('span');
      el.className = cls;
      el.textContent = text;  // runner names are data: never innerHTML
      return el;
    }
    function show(i) {
      cur = i = Math.max(0, Math.min(last, i || 0));  // NaN (zero-size chart) -> first day
      var x = x0 + dx * i;
      cross.setAttribute('x1', x);
      cross.setAttribute('x2', x);
      cross.setAttribute('visibility', 'visible');
      data.series.forEach(function (s, k) {
        dots[k].setAttribute('cx', x);
        dots[k].setAttribute('cy', top + h - h * s.v[i] / ymax);
        dots[k].setAttribute('visibility', 'visible');
      });
      tip.textContent = '';
      var head = document.createElement('b');
      head.textContent = data.days[i];
      tip.appendChild(head);
      data.series.slice().sort(function (a, b) { return b.v[i] - a.v[i]; }).forEach(function (s) {
        var row = document.createElement('div');
        row.appendChild(cell('key s' + s.c, ''));
        row.appendChild(cell('n', s.name));
        row.appendChild(cell('g', s.d[i] > 0 ? '+' + s.d[i].toFixed(1) : ''));
        row.appendChild(cell('v', s.v[i].toFixed(1)));
        tip.appendChild(row);
      });
      tip.hidden = false;
      var box = svg.getBoundingClientRect();
      var px = box.left - wrap.getBoundingClientRect().left + x * box.width / svg.viewBox.baseVal.width;
      var w = tip.offsetWidth, left = px + 14;
      if (left + w > wrap.clientWidth) left = px - 14 - w;  // flip to the left of the line
      tip.style.left = Math.max(0, left) + 'px';
    }
    function hide() {
      cur = -1;
      tip.hidden = true;
      cross.setAttribute('visibility', 'hidden');
      dots.forEach(function (d) { d.setAttribute('visibility', 'hidden'); });
    }
    function dayAt(e) {
      var box = svg.getBoundingClientRect();
      var x = (e.clientX - box.left) * svg.viewBox.baseVal.width / box.width;
      return dx ? Math.round((x - x0) / dx) : 0;
    }
    svg.addEventListener('pointerdown', function (e) { show(dayAt(e)); });
    svg.addEventListener('pointermove', function (e) { show(dayAt(e)); });
    svg.addEventListener('pointerleave', function (e) { if (e.pointerType === 'mouse') hide(); });
    document.addEventListener('pointerdown', function (e) { if (!svg.contains(e.target)) hide(); });
    svg.setAttribute('tabindex', '0');
    svg.addEventListener('focus', function () { show(cur < 0 ? last : cur); });
    svg.addEventListener('blur', hide);
    svg.addEventListener('keydown', function (e) {
      var i = cur < 0 ? last : cur;
      if (e.key === 'ArrowLeft') i -= 1;
      else if (e.key === 'ArrowRight') i += 1;
      else if (e.key === 'Home') i = 0;
      else if (e.key === 'End') i = last;
      else if (e.key === 'Escape') { hide(); return; }
      else return;
      e.preventDefault();
      show(i);
    });
  });

  // Runs table: filter by runner. The buttons stay hidden without JS.
  var chips = document.querySelector('.chips');
  if (chips) {
    var rows = document.querySelectorAll('table.runs tbody tr');
    chips.hidden = false;
    chips.addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b) return;
      var r = b.getAttribute('data-r');
      chips.querySelectorAll('button').forEach(function (x) { x.setAttribute('aria-pressed', String(x === b)); });
      rows.forEach(function (tr) { tr.hidden = r !== 'all' && tr.getAttribute('data-r') !== r; });
    });
  }
})();
"""

PAGE = """<!DOCTYPE html>
<html lang="en-GB"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<meta name="description" content="{summary}">
<meta property="og:type" content="website">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{summary}">
<meta name="theme-color" content="#f9f9f9" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#0b0b0b" media="(prefers-color-scheme: dark)">
<link rel="icon" href="{icon}">
<style>{css}</style></head>
<body><main>
<header><h1>{title}</h1><p class="sub">{dates}</p>{progress}
<p class="meta"><b>{status}</b><span>Updated <time datetime="{iso}" data-rel{stale_after}>{updated}</time></span></p></header>
{hero}{warn}
<section class="card"><h2>{board_title}</h2><ol class="board">{rows}</ol></section>
<section class="card"><h2>{chart_title}</h2>
<div class="chartwrap wide">{chart}<div class="tip" aria-hidden="true" hidden></div></div>
<div class="chartwrap narrow">{chart_narrow}<div class="tip" aria-hidden="true" hidden></div></div>
{days}</section>
{flagged}
{runs}
<footer>
<p><b>Scoring.</b> Each run scores its distance in km plus 1 km for every {climb} m climbed{descent_rule}
(the ITRA km-effort rule). So 10 km with 250 m of climb scores 12.5. Counted: {types}; at least {min_km} km;
starting within the competition dates, UK time. Ties go to more distance.</p>
<p>Updated {updated} UK time. Refreshes about every hour. The numbers behind this page: <a href="runs.json">runs.json</a>.</p>
</footer>
</main>
<script type="application/json" id="series">{series}</script>
<script>{js}</script>
</body></html>
"""

# Pages can't send headers, so the policy rides in a <meta> tag. Only the exact script above
# may run (by hash), nothing is fetched from anywhere, and the page can't be framed into a
# form or redirected by an injected <base>. Inline styles stay allowed for the bar widths.
CSP = (
    "default-src 'none'; "
    f"script-src 'sha256-{base64.b64encode(hashlib.sha256(JS.encode()).digest()).decode()}'; "
    "style-src 'unsafe-inline'; img-src data:; "
    "base-uri 'none'; form-action 'none'"
)

if __name__ == "__main__":
    sys.exit(main())
