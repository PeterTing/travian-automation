"""Adaptive once-daily public map.sql synchronization."""
from __future__ import annotations

import fcntl
import json
import os
import ssl
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import certifi

from travian.modules.dead_farm_map import (
    FETCH_TIMEOUT_SECONDS,
    USER_AGENT,
    DeadFarmStore,
    MapSqlFetchError,
    _NoRedirectHandler,
    build_map_sql_url,
    fetch_map_sql_with_metadata,
)

TAIPEI = ZoneInfo("Asia/Taipei")
# VM snapshots first became available shortly after 08:00 Taipei (00:00 UTC).
DEFAULT_UPDATE_SECONDS = 8 * 3600.0
CHECK_DELAY_SECONDS = 5 * 60.0
RETRY_SECONDS = 30 * 60.0
MAX_RETRIES = 3


def head_map_sql(server: str, *, timeout: float = FETCH_TIMEOUT_SECONDS) -> dict[str, str]:
    req = urllib.request.Request(
        build_map_sql_url(server),
        method="HEAD",
        headers={"User-Agent": USER_AGENT, "Accept": "text/plain, application/sql, */*;q=0.1",
                 "Accept-Encoding": "gzip"},
    )
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                raise MapSqlFetchError(f"Unexpected HTTP {resp.status} from map.sql HEAD")
            return {str(k).lower(): str(v) for k, v in resp.headers.items()}
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 405, 501):
            return {}
        raise MapSqlFetchError(f"Failed HEAD map.sql: {exc}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise MapSqlFetchError(f"Failed HEAD map.sql: {exc}") from exc


def parse_http_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _seconds_of_day(ts: float) -> float:
    dt = datetime.fromtimestamp(ts, TAIPEI)
    return dt.hour * 3600.0 + dt.minute * 60.0 + dt.second


def _validators(headers: dict[str, str]) -> dict[str, str]:
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    return {k: h[k] for k in ("last-modified", "etag") if h.get(k)}


class MapSyncScheduler:
    """Persist daily checks, bounded retries, and learned publication times."""

    def __init__(self, store: DeadFarmStore | None, server: str, *, state_path: str | Path | None = None):
        self.store = store
        self.server = server
        if state_path is None:
            if store is None:
                raise ValueError("store or state_path is required")
            state_path = Path(str(store.db_path) + ".map_schedule.json")
        self.state_path = Path(state_path)
        self.state: dict[str, Any] = {}

    @contextmanager
    def _locked(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.state_path) + ".lock", "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _read_all(self) -> dict[str, Any]:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {}

    def _save(self, all_state: dict[str, Any]) -> None:
        all_state[self.server] = self.state
        fd, tmp = tempfile.mkstemp(prefix=".map-schedule-", dir=str(self.state_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(all_state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _window(self, now: float) -> tuple[str, float, float]:
        seconds = float(self.state.get("estimated_update_seconds", DEFAULT_UPDATE_SECONDS))
        local = datetime.fromtimestamp(now, TAIPEI)
        midnight = datetime(local.year, local.month, local.day, tzinfo=TAIPEI)
        expected = midnight + timedelta(seconds=seconds)
        if now < expected.timestamp() + CHECK_DELAY_SECONDS:
            midnight -= timedelta(days=1)
            expected = midnight + timedelta(seconds=seconds)

        # Keep a retry window stable until the next day's estimate.
        current = self.state.get("window")
        if current:
            day = datetime.strptime(current, "%Y-%m-%d").replace(tzinfo=TAIPEI)
            next_expected = day + timedelta(days=1, seconds=seconds)
            if now < next_expected.timestamp() + CHECK_DELAY_SECONDS:
                return current, float(self.state["expected_at"]), next_expected.timestamp() + CHECK_DELAY_SECONDS
        next_expected = midnight + timedelta(days=1, seconds=seconds)
        return midnight.strftime("%Y-%m-%d"), expected.timestamp(), next_expected.timestamp() + CHECK_DELAY_SECONDS

    def _latest(self) -> tuple[str | None, str | None]:
        if self.store is None:
            return self.state.get("sha256"), None
        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT sha256, snapshot_date FROM map_snapshots WHERE server=? "
                "ORDER BY snapshot_date DESC, id DESC LIMIT 1",
                (self.server,),
            ).fetchone()
        return (str(row["sha256"]), str(row["snapshot_date"])) if row else (None, None)

    def _calibrate(self, now: float, headers: dict[str, str]) -> None:
        lm = parse_http_date(headers.get("last-modified"))
        expected = float(self.state["expected_at"])
        previous_unchanged = self.state.get("last_unchanged_at")
        exact = lm is not None and expected - 12 * 3600 <= lm <= now + 60 and (
            self.state.get("last_exact_update_at") is None or lm > float(self.state["last_exact_update_at"])
        )
        if exact:
            updated = float(lm)  # type: ignore[arg-type]
            source = "last_modified"
            observed = updated
            self.state["last_exact_update_at"] = updated
        else:
            updated = now
            source = "detected"
            if previous_unchanged is not None:
                observed = (float(previous_unchanged) + now) / 2.0
            else:
                # The first check gives only an upper bound. Remove the scheduling delay
                # rather than adding it repeatedly; ignore late process catch-up delays.
                scheduled_first = expected + CHECK_DELAY_SECONDS
                observed = min(now, scheduled_first) - CHECK_DELAY_SECONDS

        old = float(self.state.get("estimated_update_seconds", DEFAULT_UPDATE_SECONDS))
        obs = _seconds_of_day(observed)
        delta = (obs - old + 43200.0) % 86400.0 - 43200.0
        if source == "last_modified":
            new = old + 0.5 * delta
        elif previous_unchanged is not None:
            new = old + 0.5 * delta
        else:
            new = old
        self.state["estimated_update_seconds"] = new % 86400.0
        record = {
            "window": self.state["window"],
            "updated_at": updated,
            "updated_at_taipei": datetime.fromtimestamp(updated, TAIPEI).isoformat(),
            "detected_at": now,
            "source": source,
            "estimated_update_seconds": self.state["estimated_update_seconds"],
        }
        self.state["history"] = (list(self.state.get("history", [])) + [record])[-30:]

    def sync(
        self,
        now: float,
        *,
        head: Callable[[str], dict[str, str]] | None = None,
        download: Callable[[str], tuple[str, str, dict[str, str]]] | None = None,
        ingest: Callable[[str, str, str], bool] | None = None,
    ) -> dict[str, Any]:
        head = head or head_map_sql
        download = download or fetch_map_sql_with_metadata
        now = float(now)
        with self._locked():
            all_state = self._read_all()
            self.state = dict(all_state.get(self.server) or {})
            window, expected, next_day = self._window(now)
            # Keep the existing UTC label stable if the learned update time moves
            # slightly earlier across 00:00 UTC (08:00 Taipei).
            nominal = datetime.strptime(window, "%Y-%m-%d").replace(tzinfo=TAIPEI)
            snapshot_date = datetime.fromtimestamp(
                nominal.timestamp() + DEFAULT_UPDATE_SECONDS, timezone.utc
            ).strftime("%Y-%m-%d")

            if self.state.get("window") != window:
                self.state.update({
                    "window": window, "expected_at": expected, "attempts": 0,
                    "status": "pending", "next_check_at": expected + CHECK_DELAY_SECONDS,
                    "last_unchanged_at": None,
                })
                if self.store is not None:
                    with self.store._connect() as conn:
                        existing = conn.execute(
                            "SELECT 1 FROM map_snapshots WHERE server=? AND snapshot_date=?",
                            (self.server, snapshot_date),
                        ).fetchone()
                    if existing is not None:
                        self.state.update({"status": "updated", "next_check_at": next_day})

            st = self.state
            if st["status"] in ("updated", "exhausted"):
                self._save(all_state)
                return {"status": "skipped", "reason": st["status"], "next_check_at": next_day}
            if now < float(st["next_check_at"]):
                self._save(all_state)
                return {"status": "skipped", "reason": "not_due", "next_check_at": st["next_check_at"]}

            # Persist before making a request so a crash cannot reset the retry budget.
            st["attempts"] = int(st.get("attempts", 0)) + 1
            self._after_failure(now, next_day)
            self._save(all_state)

            result: dict[str, Any]
            try:
                headers = {str(k).lower(): str(v) for k, v in (head(self.server) or {}).items()}
                previous_hash, _ = self._latest()
                prev_head = st.get("head_validators") or {}
                current_head = _validators(headers)
                unchanged = False
                if previous_hash and prev_head:
                    if current_head.get("last-modified") and prev_head.get("last-modified"):
                        unchanged = current_head["last-modified"] == prev_head["last-modified"]
                    elif current_head.get("etag") and prev_head.get("etag"):
                        unchanged = current_head["etag"] == prev_head["etag"]

                if unchanged:
                    st["last_unchanged_at"] = now
                    result = {"status": "unchanged", "downloaded": False}
                else:
                    sql_text, digest, get_headers = download(self.server)
                    get_headers = {str(k).lower(): str(v) for k, v in (get_headers or {}).items()}
                    combined = dict(get_headers)
                    combined.update(headers)
                    if previous_hash is not None and digest == previous_hash:
                        st["last_unchanged_at"] = now
                        result = {"status": "unchanged", "downloaded": True}
                    else:
                        if ingest is not None:
                            added = ingest(snapshot_date, sql_text, digest)
                        elif self.store is not None:
                            added = not self.store.ingest_map_sql(
                                self.server, snapshot_date, sql_text, fetched_at=now
                            ).deduplicated
                        else:
                            added = True
                        if added:
                            self._calibrate(now, combined)
                            st["sha256"] = digest
                            st["head_validators"] = current_head or _validators(get_headers)
                            st["last_head_content_length"] = headers.get("content-length")
                            st["status"] = "updated"
                            result = {"status": "updated", "downloaded": True}
                        else:
                            st["last_unchanged_at"] = now
                            result = {"status": "unchanged", "downloaded": True}
            except (MapSqlFetchError, OSError, ValueError) as exc:
                result = {"status": "error", "error": str(exc), "downloaded": False}

            if st["status"] in ("updated", "exhausted"):
                next_day = self._window(now)[2]
                st["next_check_at"] = next_day
            self._save(all_state)
            result.update({
                "attempts": st["attempts"],
                "exhausted": st["status"] == "exhausted",
                "next_check_at": st["next_check_at"],
                "estimated_update_seconds": st.get("estimated_update_seconds", DEFAULT_UPDATE_SECONDS),
            })
            return result

    def _after_failure(self, now: float, next_day: float) -> None:
        st = self.state
        retry_at = now + RETRY_SECONDS
        if st["attempts"] > MAX_RETRIES or retry_at >= next_day:
            st["status"] = "exhausted"
            st["next_check_at"] = next_day
        else:
            st["status"] = "retry"
            st["next_check_at"] = retry_at
