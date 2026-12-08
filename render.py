"""Build the static leaderboard: site/index.html and site/runs.json.

Usage:  python render.py            (reads config.json, data/*.json, manual_runs.csv, review.csv)
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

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


# --------------------------------------------------------------------------- data


def collect(cfg: Config, data_dir: Path = DATA_DIR, root: Path = ROOT):
    runs: list[Run] = []
    sync: dict[str, dict[str, Any]] = {}
    for r in cfg.runners:
        path = data_dir / f"{r.slug}.json"
        rec = json.loads(path.read_text("utf-8")) if path.exists() else {}
        sync[r.name] = rec
        for d in rec.get("runs", []):
            d = dict(d, runner=r.name)  # name in config wins if it was edited
            runs.append(Run.from_json(d))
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


def phase(cfg: Config, today: date) -> tuple[str, int]:
    """('before'|'live'|'final', index of last day to plot)."""
    if today < cfg.start:
        return "before", -1
    if today > cfg.end:
        return "final", len(cfg.days) - 1
    return "live", (today - cfg.start).days


# --------------------------------------------------------------------------- chart


def chart_svg(
    cfg: Config,
    table: list[Standing],
    last_idx: int,
    colours: dict[str, int],
    W: int = 760,
    H: int = 320,
    variant: str = "wide",
) -> str:
    L, R, T, B = 40, 92, 16, 36  # right margin holds the end labels
    pw, ph = W - L - R, H - T - B
    n = len(cfg.days)
    ymax_data = max((s.cumulative[last_idx] for s in table), default=0) if last_idx >= 0 else 0
    ymax = nice_ceiling(max(ymax_data, 10))
    ticks = [ymax * i / 4 for i in range(5)]

    def x(i: int) -> float:
        return L + (pw * i / (n - 1) if n > 1 else pw / 2)

    def y(v: float) -> float:
        return T + ph - ph * v / ymax

    parts = [
        f'<svg class="chart {variant}" viewBox="0 0 {W} {H}" role="img" '
        f'aria-label="Cumulative km-effort per runner by day">'
    ]
    for t in ticks:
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
            f'<line class="today" x1="{x(last_idx):.1f}" x2="{x(last_idx):.1f}" '
            f'y1="{T}" y2="{T + ph}"/>'
        )

    if last_idx >= 0:
        # draw in config order so overlaps are stable; labels de-collided afterwards
        label_ys: list[tuple[float, str, int]] = []
        for s in sorted(table, key=lambda s: colours[s.runner]):
            c = colours[s.runner]
            pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(s.cumulative[: last_idx + 1]))
            parts.append(f'<polyline class="line s{c}" points="{pts}"/>')
            end_v = s.cumulative[last_idx]
            parts.append(f'<circle class="end s{c}" cx="{x(last_idx):.1f}" cy="{y(end_v):.1f}" r="4"/>')
            label_ys.append((y(end_v), s.runner, c))
        label_ys.sort()
        placed: list[float] = []
        for ly, name, c in label_ys:
            ly = max(ly, placed[-1] + 15) if placed else ly
            placed.append(ly)
            parts.append(
                f'<text class="endlabel" x="{x(last_idx) + 10:.1f}" y="{ly + 4:.1f}">'
                f'<tspan class="dot s{c}">&#9679;</tspan> {escape(name)}</text>'
            )
        # hover layer: one invisible band per plotted day
        band = pw / (n - 1) if n > 1 else pw
        for i in range(last_idx + 1):
            parts.append(
                f'<rect class="hit" data-i="{i}" x="{x(i) - band / 2:.1f}" y="{T}" '
                f'width="{band:.1f}" height="{ph}"/>'
            )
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


# --------------------------------------------------------------------------- page


def build(cfg: Config, verdicts: list[Verdict], table: list[Standing], sync: dict, now: datetime) -> str:
    local_now = now.astimezone(cfg.tz)
    today = local_now.date()
    ph, last_idx = phase(cfg, today)
    colours = {r.name: i % len(LIGHT) for i, r in enumerate(cfg.runners)}
    leader = table[0] if table else None

    if ph == "before":
        days_to = (cfg.start - today).days
        status = f"Starts {day_label(cfg.start)} · {days_to} day{'s' if days_to != 1 else ''} to go"
    elif ph == "live":
        status = f"Day {last_idx + 1} of {len(cfg.days)}"
    else:
        status = "Final result"
    progress = 0 if ph == "before" else 100 if ph == "final" else 100 * (last_idx + 1) / len(cfg.days)

    # leaderboard rows
    rows = []
    for s in table:
        c = colours[s.runner]
        gap = ""
        if leader and s is not leader and s.total < leader.total:
            gap = f'<span class="gap">{fmt(leader.total - s.total)} behind</span>'
        elif leader and s is leader and s.total > 0 and ph != "before":
            gap = '<span class="gap lead">Winner</span>' if ph == "final" else '<span class="gap lead">Leading</span>'
        rows.append(
            f'<li class="row"><span class="rank">{s.rank}</span>'
            f'<span class="who"><span class="swatch s{c}"></span>{escape(s.runner)}</span>'
            f'<span class="score"><b>{fmt(s.total)}</b> <small>km-effort</small>{gap}</span>'
            f'<span class="detail">{fmt(s.distance_km)} km · {s.ascent_m:,.0f} m climb · '
            f"{s.runs} run{'s' if s.runs != 1 else ''}</span></li>"
        )

    # warnings about stale data
    warnings = []
    for r in cfg.runners:
        rec = sync.get(r.name) or {}
        if rec.get("last_error"):
            since = rec.get("error_since")
            since_txt = when_label(datetime.fromisoformat(since).astimezone(cfg.tz)) if since else "recently"
            warnings.append(
                f"<li><b>{escape(r.name)}</b>: {escape(rec['last_error'])} since {since_txt}. "
                "Their runs after that may be missing.</li>"
            )
        elif not rec:
            warnings.append(f"<li><b>{escape(r.name)}</b>: not synced yet.</li>")

    flagged = [v for v in verdicts if v.status == FLAGGED]
    counted = sorted((v for v in verdicts if v.status == COUNTED), key=lambda v: v.run.start_local, reverse=True)

    run_rows = []
    for v in counted:
        r = v.run
        c = colours[r.runner]
        note = "Added by hand" if r.source == "manual" else ""
        if r.note:
            note = f"{note}: {r.note}" if note else r.note
        if v.reason:
            note = f"{note}; {v.reason}" if note else v.reason
        run_rows.append(
            f'<tr><td class="when">{short_when(r.start_local)}</td>'
            f'<td class="who2"><span class="swatch s{c}"></span>{escape(r.runner)}</td>'
            f'<td class="num">{fmt(r.distance_km, 2)}</td><td class="num">{r.ascent_m:,.0f}</td>'
            f'<td class="num"><b>{fmt(v.effort)}</b></td><td class="note">{escape(note)}</td></tr>'
        )
    runs_table = (
        "<table><thead><tr><th>When</th><th>Runner</th><th class='num'>km</th>"
        "<th class='num'>Climb (m)</th><th class='num'>km-effort</th><th>Note</th></tr></thead>"
        f"<tbody>{''.join(run_rows)}</tbody></table>"
        if run_rows
        else '<p class="muted">No runs yet.</p>'
    )

    flagged_html = ""
    if flagged:
        items = "".join(
            f"<li>{escape(v.run.runner)}, {when_label(v.run.start_local)}: "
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

    warn_html = (
        f'<section class="card warn"><h2>Sync problems</h2><ul>{"".join(warnings)}</ul></section>'
        if warnings and ph != "final"
        else ""
    )

    series_js = json.dumps(
        {
            "days": [day_label(d) for d in cfg.days],
            "series": [
                {"name": s.runner, "c": colours[s.runner], "v": [round(v, 1) for v in s.cumulative]}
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

    return PAGE.format(
        title=escape(cfg.title),
        dates=f"{day_label(cfg.start)} {cfg.start.year} – {day_label(cfg.end)} {cfg.end.year}",
        status=escape(status),
        progress=f"{progress:.1f}",
        rows="".join(rows),
        chart=chart_svg(cfg, table, last_idx, colours),
        chart_narrow=chart_svg(cfg, table, last_idx, colours, W=360, H=280, variant="narrow"),
        warn=warn_html,
        flagged=flagged_html,
        runs=runs_table,
        n_runs=len(counted),
        climb=f"{climb:g}",
        descent_rule=descent_rule,
        types=escape(types),
        min_km=f"{cfg.min_distance_km:g}",
        updated=when_label(local_now.replace(tzinfo=None)),
        series=series_js.replace("</", "<\\/"),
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
:root{color-scheme:light;--plane:#f9f9f9;--surface:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;
--axis:#c2c2c2;--ring:rgba(11,11,11,.10);--warn-bg:#fff7e6;--warn-ink:#7a4b00;
--s0:#257de0;--s1:#f47230;--s2:#00b894;--s3:#f2a600;--s4:#ee7fac;--s5:#008a17;--s6:#6a4ce2;--s7:#ec4647}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--plane:#0b0b0b;--surface:#191919;--ink:#efefef;
--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.10);--warn-bg:#2a2112;--warn-ink:#f3c97a;
--s0:#338ced;--s1:#e76624;--s2:#00a888;--s3:#d28e05;--s4:#e24d8b;--s5:#0aac23;--s6:#9887ef;--s7:#eb6263}}
*{box-sizing:border-box}
body{margin:0;background:var(--plane);color:var(--ink);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:880px;margin:0 auto;padding:28px 16px 48px}
header h1{font-size:28px;margin:0 0 2px;letter-spacing:-.01em}
header p{margin:0;color:var(--ink2)}
.progress{height:4px;background:var(--grid);border-radius:2px;margin:14px 0 22px;overflow:hidden}
.progress span{display:block;height:100%;background:var(--ink);border-radius:2px}
.card{background:var(--surface);border-radius:12px;box-shadow:0 0 0 1px var(--ring);padding:18px 20px;margin:0 0 16px}
.card h2{font-size:15px;margin:0 0 12px;color:var(--ink2);font-weight:600}
ol.board{list-style:none;margin:0;padding:0}
.row{display:grid;grid-template-columns:32px 1fr auto;grid-template-areas:"rank who score" "rank detail score";
align-items:baseline;column-gap:10px;padding:12px 0;border-top:1px solid var(--grid)}
.row:first-child{border-top:0;padding-top:4px}
.rank{grid-area:rank;font-size:22px;font-weight:700;color:var(--ink2);font-variant-numeric:tabular-nums}
.who{grid-area:who;font-size:18px;font-weight:600}
.score{grid-area:score;text-align:right;align-self:start}.score b{font-size:26px;letter-spacing:-.01em}
.score small{color:var(--ink2)}
.detail{grid-area:detail;color:var(--ink2);font-size:13px}
.gap{display:block;text-align:right;color:var(--ink2);font-size:13px}
.gap.lead{color:var(--ink);font-weight:600}
.swatch{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:8px;vertical-align:1px}
.swatch.s0,.dot.s0{background:var(--s0);fill:var(--s0)}.swatch.s1,.dot.s1{background:var(--s1);fill:var(--s1)}
.swatch.s2,.dot.s2{background:var(--s2);fill:var(--s2)}.swatch.s3,.dot.s3{background:var(--s3);fill:var(--s3)}
.swatch.s4,.dot.s4{background:var(--s4);fill:var(--s4)}.swatch.s5,.dot.s5{background:var(--s5);fill:var(--s5)}
.swatch.s6,.dot.s6{background:var(--s6);fill:var(--s6)}.swatch.s7,.dot.s7{background:var(--s7);fill:var(--s7)}
.chartwrap{position:relative}.chartwrap.narrow{display:none}
td.when,td.who2{white-space:nowrap}
svg.chart{width:100%;height:auto;display:block;font:12px system-ui,-apple-system,"Segoe UI",sans-serif}
.grid{stroke:var(--grid);stroke-width:1}.axis{stroke:var(--axis);stroke-width:1}
.today{stroke:var(--axis);stroke-dasharray:3 4}
.tick{fill:var(--ink2);font-variant-numeric:tabular-nums}.empty{fill:var(--ink2);font-size:14px}
.line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.end{stroke:var(--surface);stroke-width:2}
.line.s0{stroke:var(--s0)}.line.s1{stroke:var(--s1)}.line.s2{stroke:var(--s2)}.line.s3{stroke:var(--s3)}
.line.s4{stroke:var(--s4)}.line.s5{stroke:var(--s5)}.line.s6{stroke:var(--s6)}.line.s7{stroke:var(--s7)}
.end.s0{fill:var(--s0)}.end.s1{fill:var(--s1)}.end.s2{fill:var(--s2)}.end.s3{fill:var(--s3)}
.end.s4{fill:var(--s4)}.end.s5{fill:var(--s5)}.end.s6{fill:var(--s6)}.end.s7{fill:var(--s7)}
.endlabel{fill:var(--ink);font-weight:600}
.hit{fill:transparent;cursor:crosshair}.cross{stroke:var(--axis);stroke-width:1}
.tip{position:absolute;pointer-events:none;background:var(--surface);box-shadow:0 0 0 1px var(--ring),0 4px 14px rgba(0,0,0,.12);
border-radius:8px;padding:8px 10px;font-size:13px;min-width:150px;display:none}
.tip b{display:block;margin-bottom:4px}.tip div{display:flex;justify-content:space-between;gap:12px}
.tip span.v{font-variant-numeric:tabular-nums;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;color:var(--ink2);font-weight:600;font-size:12px;padding:6px 8px;border-bottom:1px solid var(--axis)}
td{padding:8px;border-bottom:1px solid var(--grid);vertical-align:top}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.note{color:var(--ink2);font-size:13px}
.tablewrap{overflow-x:auto}
.warn{background:var(--warn-bg);color:var(--warn-ink);box-shadow:none}.warn h2{color:inherit}
.warn ul,.notice ul{margin:0;padding-left:18px}
.muted{color:var(--ink2)}
footer{color:var(--ink2);font-size:13px;margin-top:24px}
code{font-size:12px}
@media (max-width:560px){.row{grid-template-areas:"rank who score" "rank detail detail"}
main{padding:20px 12px 40px}.card{padding:16px 14px}
.score b{font-size:21px}.who{font-size:16px}
.chartwrap.wide{display:none}.chartwrap.narrow{display:block}
table{font-size:13px}th,td{padding:7px 4px}th:nth-child(6),td.note{display:none}}
"""

JS = """
(function(){
  var d = JSON.parse(document.getElementById('series').textContent);
  document.querySelectorAll('.chartwrap').forEach(function(wrap){
  var svg = wrap.querySelector('svg.chart'), tip = wrap.querySelector('.tip');
  var cross = svg && svg.querySelector('.cross'); if(!cross) return;
  function show(rect){
    var i = +rect.getAttribute('data-i');
    var x = +rect.getAttribute('x') + (+rect.getAttribute('width'))/2;
    cross.setAttribute('x1', x); cross.setAttribute('x2', x); cross.setAttribute('visibility','visible');
    var rows = d.series.slice().sort(function(a,b){return b.v[i]-a.v[i];}).map(function(s){
      return '<div><span><span class="swatch s'+s.c+'"></span>'+s.name.replace(/</g,'&lt;')+
             '</span><span class="v">'+s.v[i].toFixed(1)+'</span></div>';
    }).join('');
    tip.innerHTML = '<b>'+d.days[i]+'</b>'+rows;
    tip.style.display = 'block';
    var vb = svg.viewBox.baseVal, scale = svg.getBoundingClientRect().width / vb.width;
    var px = x * scale, w = tip.offsetWidth;
    tip.style.left = Math.max(0, Math.min(px + 12, wrap.clientWidth - w)) + 'px';
    tip.style.top = '8px';
  }
  function hide(){ tip.style.display='none'; cross.setAttribute('visibility','hidden'); }
  svg.querySelectorAll('rect.hit').forEach(function(r){
    r.addEventListener('mouseenter', function(){ show(r); });
    r.addEventListener('touchstart', function(){ show(r); }, {passive:true});
  });
  svg.addEventListener('mouseleave', hide);
  });
})();
"""

PAGE = """<!DOCTYPE html>
<html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>{css}</style></head>
<body><main>
<header><h1>{title}</h1><p>{dates} · {status}</p></header>
<div class="progress" aria-hidden="true"><span style="width:{progress}%"></span></div>
{warn}
<section class="card"><h2>Leaderboard</h2><ol class="board">{rows}</ol></section>
<section class="card"><h2>km-effort so far</h2>
<div class="chartwrap wide">{chart}<div class="tip" role="tooltip"></div></div>
<div class="chartwrap narrow">{chart_narrow}<div class="tip" role="tooltip"></div></div></section>
{flagged}
<section class="card"><h2>Runs ({n_runs})</h2><div class="tablewrap">{runs}</div></section>
<footer>
<p><b>Scoring.</b> Each run scores its distance in km plus 1 km for every {climb} m climbed{descent_rule}
(the ITRA km-effort rule). So 10 km with 250 m of climb scores 12.5. Counted: {types}; at least {min_km} km;
starting within the competition dates, UK time. Ties go to more distance.</p>
<p>Updated {updated} UK time. Refreshes about every hour.</p>
</footer>
</main>
<script type="application/json" id="series">{series}</script>
<script>{js}</script>
</body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
