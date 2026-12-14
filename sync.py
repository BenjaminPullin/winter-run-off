"""Pull each runner's activities from the Garmin Personal API into data/<runner>.json.

Usage:
    python sync.py                 # sync every runner whose key env var is set
    python sync.py --sample        # also save ONE raw activity per runner to samples/
                                   # (local only, git-ignored) to check field names
    python sync.py --verbose       # full tracebacks (local debugging only: never in CI)
    python sync.py --scheduled     # the hourly Action: once the competition is over, pulls
                                   # each runner one last time (if the midnight sync didn't),
                                   # then does nothing, so the final results stay frozen

Keys come only from environment variables named in config.json ("secret").
Tokens live in a temporary directory that is deleted at the end of each runner.
If Garmin fails for a runner, their last good data is kept and the error recorded,
so one expired key never wipes someone off the leaderboard.

data/*.json is committed to a public repo, so it holds only activities of a counted
type, and `last_error` is always one of our own fixed messages: never the text of a
third-party exception, which can quote request headers (and so the key).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from scoring import (
    ROOT,
    Config,
    Runner,
    UnrecognisedActivity,
    activity_type_of,
    load_config,
    parse_garmin_activity,
)

DATA_DIR = ROOT / "data"
SAMPLE_DIR = ROOT / "samples"
PAGE_SIZE = 100
MAX_PAGES = 20  # 2,000 activities: far beyond three weeks of anyone's training
RETRY_STATUSES = {429, 500, 502, 503, 504}
REQUEST_TIMEOUT = 15.0  # seconds; 3 runners x worst-case retries stays inside the step timeout

log = logging.getLogger("sync")


class SyncError(Exception):
    """A failure whose message we wrote ourselves, so it is safe to publish."""


class ActivitySource(Protocol):
    def search_activities(self, *, start: int, limit: int, start_date: str, end_date: str) -> Any: ...


def garmin_source(api_key: str, token_dir: Path) -> ActivitySource:
    """Exchange a Personal API key for a bearer token and return a client."""
    from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator

    with PersonalApiAuthenticator(
        bearer_token_cache_file=token_dir / "token.json", timeout=REQUEST_TIMEOUT
    ) as auth:
        token = _with_retries(lambda: auth.obtain_token(api_key, force_refresh=True))
    return GarminPersonalApiClient(token.access_token, timeout=REQUEST_TIMEOUT)


def check_key(api_key: str, secret: str) -> None:
    """A key pasted with a line break or odd character makes `requests` raise an error
    that quotes the whole Authorization header. Catch it before any request is made."""
    if not api_key:
        raise SyncError(f"no key: environment variable {secret} is not set")
    if not api_key.isascii() or not api_key.isprintable() or any(c.isspace() for c in api_key):
        raise SyncError(f"the key in {secret} contains a space, line break or odd character: re-paste it")


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _with_retries(fn: Callable[[], Any], attempts: int = 3, base_delay: float = 5.0) -> Any:
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised unless retryable
            status = _status_of(exc)
            retryable = status in RETRY_STATUSES or status is None and _is_network_error(exc)
            if not retryable or i == attempts - 1:
                raise
            delay = base_delay * (2**i)
            log.warning("Garmin returned %s; retrying in %.0f s", status or "a network error", delay)
            time.sleep(delay)


def _is_network_error(exc: BaseException) -> bool:
    try:
        import requests

        return isinstance(exc, (requests.ConnectionError, requests.Timeout))
    except ImportError:  # pragma: no cover
        return False


def public_message(exc: BaseException) -> str:
    """What goes into data/*.json and onto the public page. Built only from our own text."""
    status = _status_of(exc)
    if status in (401, 403):
        return "Garmin rejected the key (expired or deleted?)"
    if status == 429:
        return "Garmin rate-limited the request"
    if status is not None:
        return f"Garmin returned HTTP {status}"
    if isinstance(exc, (SyncError, UnrecognisedActivity)):  # our messages; keys names only
        return str(exc).split("\n")[0][:200]
    if _is_network_error(exc):
        return "could not reach Garmin"
    return f"sync failed ({type(exc).__name__})"


def _items(page: Any) -> list[dict[str, Any]]:
    if page is None:  # the client returns None for an empty body
        return []
    if isinstance(page, list):
        return page
    if isinstance(page, dict):
        for key in ("activities", "activityList", "data", "items"):
            if isinstance(page.get(key), list):
                return page[key]
    raise SyncError(f"unexpected search response shape: {type(page).__name__}")


def fetch_raw(source: ActivitySource, cfg: Config) -> list[dict[str, Any]]:
    """All activities in the window, padded by a day each side for timezone edges."""
    start_date = (cfg.start - timedelta(days=1)).isoformat()
    end_date = (cfg.end + timedelta(days=1)).isoformat()
    out: list[dict[str, Any]] = []
    for page_no in range(MAX_PAGES):
        page = _with_retries(
            lambda: source.search_activities(
                start=page_no * PAGE_SIZE, limit=PAGE_SIZE, start_date=start_date, end_date=end_date
            )
        )
        items = [i for i in _items(page) if isinstance(i, dict)]
        out.extend(items)
        if len(items) < PAGE_SIZE:
            return out
    raise SyncError(f"more than {MAX_PAGES * PAGE_SIZE} activities in the window")


def _load_previous(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        previous = json.loads(path.read_text("utf-8"))
        return previous if isinstance(previous, dict) else {}
    except (OSError, ValueError) as exc:
        # A merge-conflict marker or half-written file must not stop everyone's sync.
        log.error("%s is unreadable (%s); starting it afresh", path.name, type(exc).__name__)
        return {}


def _stored_runs_in_window(previous: dict[str, Any], cfg: Config) -> int:
    n = 0
    for r in previous.get("runs", []):
        try:
            day = date.fromisoformat(str(r["start_local"])[:10])
        except (KeyError, TypeError, ValueError):
            continue
        n += cfg.start <= day <= cfg.end
    return n


def _write_atomic(path: Path, record: dict[str, Any]) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=1) + "\n", "utf-8")
    os.replace(tmp, path)


def sync_runner(
    runner: Runner,
    cfg: Config,
    make_source: Callable[[str, Path], ActivitySource] = garmin_source,
    data_dir: Path = DATA_DIR,
    save_sample: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    path = data_dir / f"{runner.slug}.json"
    previous = _load_previous(path)
    record: dict[str, Any] = {
        "runner": runner.name,
        "fetched_at": previous.get("fetched_at"),
        "runs": previous.get("runs", []),
        "skipped": previous.get("skipped", 0),
        "last_error": None,
        "error_since": None,
    }

    api_key = os.environ.get(runner.secret, "").strip()
    try:
        check_key(api_key, runner.secret)
        with tempfile.TemporaryDirectory(prefix="garmin-") as tmp:
            source = make_source(api_key, Path(tmp))
            try:
                raw = fetch_raw(source, cfg)
            finally:
                close = getattr(source, "close", None)
                if callable(close):
                    close()

        if save_sample and raw:  # before any "unreadable" error: that's when it's needed
            SAMPLE_DIR.mkdir(exist_ok=True)
            sample = SAMPLE_DIR / f"{runner.slug}-activity.json"
            sample.write_text(json.dumps(raw[0], indent=2), "utf-8")
            log.info("Saved one raw activity to %s (do not commit it)", sample)

        runs, skipped, unreadable_countable, other_types = [], 0, 0, 0
        for item in raw:
            try:
                run = parse_garmin_activity(item, runner.name, cfg.tz)
            except (ValueError, TypeError) as exc:  # UnrecognisedActivity is a ValueError
                skipped += 1
                kind = activity_type_of(item)
                unreadable_countable += kind is None or kind in cfg.count_types
                log.warning("%s: skipped a %s activity (%s)", runner.name, kind or "?", exc)
                continue
            if run.type_key in cfg.count_types:
                runs.append(run.to_json())
            else:
                other_types += 1  # walks, rides, gym: never published
        if unreadable_countable and not runs:
            raise SyncError(
                "no run could be read - field names may differ; run `python sync.py --sample`"
            )
        stored = _stored_runs_in_window(previous, cfg)
        if not raw and stored:
            raise SyncError(f"Garmin returned no activities, though {stored} were saved before")

        runs.sort(key=lambda r: r["start_local"])
        record.update(runs=runs, skipped=skipped, fetched_at=now.isoformat(timespec="seconds"))
        log.info(
            "%s: %d runs in window (%d other activities, %d unreadable)",
            runner.name, len(runs), other_types, skipped,
        )
    except Exception as exc:  # noqa: BLE001 - one runner's failure must not stop the rest
        message = public_message(exc)
        log.error("%s: %s - keeping previous data", runner.name, message)
        log.debug("details", exc_info=True)  # --verbose only; may quote request headers
        record["last_error"] = message
        record["error_since"] = previous.get("error_since") or now.isoformat(timespec="seconds")

    data_dir.mkdir(parents=True, exist_ok=True)
    # Only rewrite when something changed, so git doesn't get an hourly no-op commit.
    stable = {k: v for k, v in record.items() if k != "fetched_at"}
    prev_stable = {k: v for k, v in previous.items() if k != "fetched_at"}
    old = previous.get("fetched_at")
    if stable != prev_stable or not path.exists():
        _write_atomic(path, record)
    elif _after_finish(record["fetched_at"], cfg) and not _after_finish(old, cfg):
        # the first pull after the finish is always saved: it's what freezes the result
        _write_atomic(path, record)
    elif record["fetched_at"] and old and _hours_between(old, record["fetched_at"]) >= 6:
        # keep fetched_at fresh on disk too, but only if it moved by > 6 h (limits commits)
        _write_atomic(path, record)
    return record


def _hours_between(a: str, b: str) -> float:
    try:
        return abs((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()) / 3600
    except (TypeError, ValueError):
        return float("inf")


def is_over(cfg: Config, now: datetime) -> bool:
    """True from midnight (UK time) after the last day."""
    return now.astimezone(cfg.tz).replace(tzinfo=None) >= cfg.window_end


def _after_finish(fetched_at: Any, cfg: Config) -> bool:
    try:
        return is_over(cfg, datetime.fromisoformat(fetched_at))
    except (TypeError, ValueError):
        return False


def pulled_after_finish(runner: Runner, cfg: Config, data_dir: Path | None = None) -> bool:
    """Has this runner's data been pulled from Garmin since the competition ended?"""
    previous = _load_previous((data_dir or DATA_DIR) / f"{runner.slug}.json")
    return _after_finish(previous.get("fetched_at"), cfg)


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--sample", action="store_true", help="save one raw activity per runner")
    parser.add_argument("--only", help="sync just this runner (name)")
    parser.add_argument("--verbose", action="store_true", help="log full errors (local use only)")
    parser.add_argument("--scheduled", action="store_true",
                        help="hourly run: skip once the competition is over")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    # The Garmin client logs request URLs at INFO; they hold no secrets, but keep logs short.
    logging.getLogger("garmin_personal_api").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    cfg = load_config()
    runners = [r for r in cfg.runners if not args.only or r.name.lower() == args.only.lower()]
    if not runners:
        parser.error(f"no runner called {args.only!r} in config.json")
    if args.scheduled and is_over(cfg, now or datetime.now(timezone.utc)):
        # GitHub often drops scheduled runs, the midnight one included, so the first
        # scheduled run after the finish pulls anyone not yet pulled since; then it's frozen.
        runners = [r for r in runners if not pulled_after_finish(r, cfg)]
        if not runners:
            log.info("The competition is over and the final sync has run: results are frozen. "
                     "Run the workflow by hand to pull a late upload.")
            return 0
        log.info("The competition is over: final pull for %s", ", ".join(r.name for r in runners))
    failures = sum(
        1 for r in runners if sync_runner(r, cfg, save_sample=args.sample)["last_error"]
    )
    # Exit 0 even on failures: the page still renders with a stale-data warning.
    if failures == len(runners):
        log.error("Every runner failed to sync.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
