"""Pull each runner's activities from the Garmin Personal API into data/<runner>.json.

Usage:
    python sync.py                 # sync every runner whose key env var is set
    python sync.py --sample        # also save ONE raw activity per runner to samples/
                                   # (local only, git-ignored) to check field names

Keys come only from environment variables named in config.json ("secret").
Tokens live in a temporary directory that is deleted at the end of each runner.
If Garmin fails for a runner, their last good data is kept and the error recorded,
so one expired key never wipes someone off the leaderboard.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from scoring import ROOT, Config, Runner, UnrecognisedActivity, load_config, parse_garmin_activity

DATA_DIR = ROOT / "data"
SAMPLE_DIR = ROOT / "samples"
PAGE_SIZE = 100
MAX_PAGES = 20  # 2,000 activities: far beyond three weeks of anyone's training
RETRY_STATUSES = {429, 500, 502, 503, 504}

log = logging.getLogger("sync")


class ActivitySource(Protocol):
    def search_activities(self, *, start: int, limit: int, start_date: str, end_date: str) -> Any: ...


def garmin_source(api_key: str, token_dir: Path) -> ActivitySource:
    """Exchange a Personal API key for a bearer token and return a client."""
    from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator

    with PersonalApiAuthenticator(bearer_token_cache_file=token_dir / "token.json") as auth:
        token = _with_retries(lambda: auth.obtain_token(api_key, force_refresh=True))
    return GarminPersonalApiClient(token.access_token)


def _status_of(exc: Exception) -> int | None:
    return getattr(exc, "status_code", None)


def _with_retries(fn: Callable[[], Any], attempts: int = 4, base_delay: float = 5.0) -> Any:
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


def _is_network_error(exc: Exception) -> bool:
    try:
        import requests

        return isinstance(exc, (requests.ConnectionError, requests.Timeout))
    except ImportError:  # pragma: no cover
        return False


def _items(page: Any) -> list[dict[str, Any]]:
    if page is None:
        return []
    if isinstance(page, list):
        return page
    if isinstance(page, dict):
        for key in ("activities", "activityList", "data", "items"):
            if isinstance(page.get(key), list):
                return page[key]
    raise UnrecognisedActivity(f"unexpected search response shape: {type(page).__name__}")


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
        items = _items(page)
        out.extend(items)
        if len(items) < PAGE_SIZE:
            break
    return out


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
    previous: dict[str, Any] = json.loads(path.read_text("utf-8")) if path.exists() else {}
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
        if not api_key:
            raise RuntimeError(f"no key: environment variable {runner.secret} is not set")
        with tempfile.TemporaryDirectory(prefix="garmin-") as tmp:
            source = make_source(api_key, Path(tmp))
            raw = fetch_raw(source, cfg)
            close = getattr(source, "close", None)
            if callable(close):
                close()

        runs, skipped = [], 0
        for item in raw:
            try:
                runs.append(parse_garmin_activity(item, runner.name, cfg.tz).to_json())
            except UnrecognisedActivity as exc:
                skipped += 1
                log.warning("%s: skipped an activity (%s)", runner.name, exc)
        if raw and skipped == len(raw):
            raise UnrecognisedActivity(
                "no activity could be read - field names may differ; run `python sync.py --sample`"
            )
        if save_sample and raw:
            SAMPLE_DIR.mkdir(exist_ok=True)
            sample = SAMPLE_DIR / f"{runner.slug}-activity.json"
            sample.write_text(json.dumps(raw[0], indent=2), "utf-8")
            log.info("Saved one raw activity to %s (do not commit it)", sample)

        runs.sort(key=lambda r: r["start_local"])
        record.update(runs=runs, skipped=skipped, fetched_at=now.isoformat(timespec="seconds"))
        log.info("%s: %d activities in window (%d unreadable)", runner.name, len(runs), skipped)
    except Exception as exc:  # noqa: BLE001 - one runner's failure must not stop the rest
        status = _status_of(exc)
        if status == 401:
            message = "Garmin rejected the key (expired or deleted?)"
        elif status == 429:
            message = "Garmin rate-limited the request"
        elif status is not None:
            message = f"Garmin returned HTTP {status}"
        else:
            message = str(exc).split("\n")[0][:200]
        log.error("%s: %s - keeping previous data", runner.name, message)
        record["last_error"] = message
        record["error_since"] = previous.get("error_since") or now.isoformat(timespec="seconds")

    data_dir.mkdir(parents=True, exist_ok=True)
    # Only rewrite when something changed, so git doesn't get an hourly no-op commit.
    stable = {k: v for k, v in record.items() if k != "fetched_at"}
    prev_stable = {k: v for k, v in previous.items() if k != "fetched_at"}
    if stable != prev_stable or not path.exists():
        path.write_text(json.dumps(record, indent=1) + "\n", "utf-8")
    else:
        # keep fetched_at fresh on disk too, but only if it moved by > 6 h (limits commits)
        old = previous.get("fetched_at")
        if record["fetched_at"] and old and _hours_between(old, record["fetched_at"]) >= 6:
            path.write_text(json.dumps(record, indent=1) + "\n", "utf-8")
    return record


def _hours_between(a: str, b: str) -> float:
    return abs((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()) / 3600


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--sample", action="store_true", help="save one raw activity per runner")
    parser.add_argument("--only", help="sync just this runner (name)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # The Garmin client logs request URLs at INFO; they hold no secrets, but keep logs short.
    logging.getLogger("garmin_personal_api").setLevel(logging.WARNING)

    cfg = load_config()
    runners = [r for r in cfg.runners if not args.only or r.name.lower() == args.only.lower()]
    if not runners:
        parser.error(f"no runner called {args.only!r} in config.json")
    failures = sum(
        1 for r in runners if sync_runner(r, cfg, save_sample=args.sample)["last_error"]
    )
    # Exit 0 even on failures: the page still renders with a stale-data warning.
    if failures == len(runners):
        log.error("Every runner failed to sync.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
