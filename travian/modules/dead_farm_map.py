"""Public map.sql snapshot fetcher, SQLite store, seeder, and 3-day dead-farm detector.

Standalone module for travian-automation (referencing travian-tools's x_world SQL
parsing rules). Only performs unauthenticated HEAD/GET https://<world>/map.sql requests
with no cookies, no credentials, and no redirects.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

import certifi

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DB_PATH = ROOT / "data" / "dead_farms.sqlite3"

MAX_MAP_SQL_BYTES = 64 * 1024 * 1024  # 64 MiB
FETCH_TIMEOUT_SECONDS = 60.0
USER_AGENT = "travian-automation-map-sql/1.0 (+public map.sql)"

_TRAVIAN_HOST = re.compile(r"^(?:[a-z0-9-]+\.)+travian\.com$")
_INSERT_PREFIX = re.compile(r"INSERT\s+INTO\s+\x60?x_world\x60?\s+VALUES\s*", re.IGNORECASE)
_DATE_IN_NAME = re.compile(r"(20\d{2}-\d{2}-\d{2})")


class MapSqlFetchError(RuntimeError):
    """Raised when public map.sql cannot be fetched or decoded safely."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MapSqlFetchError(f"Refusing redirect ({code}) when fetching map.sql")


@dataclass(frozen=True)
class MapVillage:
    field_id: int
    x: int
    y: int
    tribe_id: int
    village_id: int
    village_name: str
    player_id: int
    player_name: str
    alliance_id: int | None
    alliance_name: str | None
    population: int
    region: str | None = None
    is_capital: bool = False


@dataclass(frozen=True)
class IngestResult:
    server: str
    snapshot_date: str
    sha256: str
    village_count: int
    deduplicated: bool


@dataclass(frozen=True)
class DeadFarmCandidate:
    village_id: int
    x: int
    y: int
    tribe_id: int
    village_name: str
    player_id: int
    player_name: str
    alliance_id: int | None
    alliance_name: str | None
    population: int
    inactive_days: int
    distance: float


@dataclass(frozen=True)
class RaidMetrics:
    village_id: int
    window_hours: float
    raid_count: int
    total_haul: int
    avg_haul: float
    avg_fill_ratio: float | None
    any_red_or_yellow: bool
    last_raid_at: float | None
    last_raid_haul: int | None
    last_raid_capacity: int | None
    last_raid_fill_ratio: float | None
    last_raid_sword: str | None
    # Median haul of the raids after the first recorded one (the initial stockpile sweep).
    # None when fewer than 2 raids are in the window.
    steady_haul: float | None = None
    # Recent (last up to 5 raids) average fill ratio and trailing consecutive >=95%-full green raids.
    recent_avg_fill_ratio: float | None = None
    recent_full_streak: int = 0


def normalize_server(server_url: str) -> str:
    """Return canonical https://<host> for a Travian game-world URL."""
    raw = server_url.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not _TRAVIAN_HOST.match(host):
        raise MapSqlFetchError(f"Refusing non-Travian server URL: {server_url!r}")
    if parts.username or parts.password or parts.port not in (None, 443):
        raise MapSqlFetchError(f"Refusing server URL with credentials/port: {server_url!r}")
    return f"https://{host}"


def build_map_sql_url(server_url: str) -> str:
    """Return canonical https://<host>/map.sql URL."""
    return f"{normalize_server(server_url)}/map.sql"


def decode_map_sql(raw: bytes) -> str:
    """Decode plain or gzipped map.sql payload with a size cap."""
    if len(raw) > MAX_MAP_SQL_BYTES:
        raise MapSqlFetchError("map.sql payload exceeds maximum allowed size")
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError) as exc:
            raise MapSqlFetchError(f"Invalid gzip map.sql payload: {exc}") from exc
        if len(raw) > MAX_MAP_SQL_BYTES:
            raise MapSqlFetchError("Decompressed map.sql payload exceeds maximum allowed size")
    return raw.decode("utf-8", errors="replace")


def fetch_map_sql_with_metadata(server_url: str, *, timeout: float = FETCH_TIMEOUT_SECONDS) -> tuple[str, str, dict[str, str]]:
    """Fetch public GET /map.sql without cookies, auth headers, or redirects.

    Returns (sql_text, sha256_hex, response metadata).
    """
    url = build_map_sql_url(server_url)
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/plain, application/sql, */*;q=0.1",
            "Accept-Encoding": "gzip",
        },
    )
    ssl_ctx = ssl.create_default_context(cafile=certifi.where())
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_ctx),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            response_headers = getattr(resp, "headers", None) or {}
            metadata = {str(k).lower(): str(v) for k, v in response_headers.items()}
            status = getattr(resp, "status", 200)
            if status != 200:
                raise MapSqlFetchError(f"Unexpected HTTP {status} from {url}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_MAP_SQL_BYTES:
                    raise MapSqlFetchError("map.sql stream exceeded maximum allowed size")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except MapSqlFetchError:
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise MapSqlFetchError(f"Failed fetching {url}: {exc}") from exc

    text = decode_map_sql(raw)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text, digest, metadata


def fetch_map_sql(server_url: str, *, timeout: float = FETCH_TIMEOUT_SECONDS) -> tuple[str, str]:
    text, digest, _metadata = fetch_map_sql_with_metadata(server_url, timeout=timeout)
    return text, digest


def _split_sql_tuples(values: str) -> list[list[str | None]]:
    """Split (..),(..); SQL VALUES into unescaped token lists."""
    rows: list[list[str | None]] = []
    i = 0
    n = len(values)
    while i < n:
        if values[i] != "(":
            i += 1
            continue
        i += 1
        row: list[str | None] = []
        while i < n:
            while i < n and values[i] in " \t":
                i += 1
            if i < n and values[i] == "'":
                i += 1
                buf: list[str] = []
                while i < n:
                    ch = values[i]
                    if ch == "\\" and i + 1 < n:
                        nxt = values[i + 1]
                        buf.append({"n": "\n", "r": "\r", "t": "\t", "0": "\0"}.get(nxt, nxt))
                        i += 2
                    elif ch == "'" and i + 1 < n and values[i + 1] == "'":
                        buf.append("'")
                        i += 2
                    elif ch == "'":
                        i += 1
                        break
                    else:
                        buf.append(ch)
                        i += 1
                row.append("".join(buf))
            else:
                j = i
                while j < n and values[j] not in ",)":
                    j += 1
                tok = values[i:j].strip()
                row.append(None if tok.upper() == "NULL" else tok)
                i = j
            while i < n and values[i] in " \t":
                i += 1
            if i < n and values[i] == ",":
                i += 1
                continue
            if i < n and values[i] == ")":
                i += 1
                break
        rows.append(row)
    return rows


def _sql_bool(tok: str | None) -> bool:
    return tok is not None and tok.strip().upper() in {"TRUE", "1"}


def _village_from_sql_row(row: list[str | None]) -> MapVillage | None:
    if len(row) < 11:
        return None
    try:
        def _int(val: str | None) -> int | None:
            return int(val) if val not in (None, "") else None

        field_id = _int(row[0])
        x = _int(row[1])
        y = _int(row[2])
        tribe_id = _int(row[3]) or 0
        village_id = _int(row[4])
        player_id = _int(row[6])
        if None in (field_id, x, y, village_id, player_id):
            return None
        aid = _int(row[8])
        population = _int(row[10]) or 0
        return MapVillage(
            field_id=field_id,
            x=x,
            y=y,
            tribe_id=tribe_id,
            village_id=village_id,
            village_name=row[5] or "",
            player_id=player_id,
            player_name=row[7] or "",
            alliance_id=aid if aid and aid > 0 else None,
            alliance_name=(row[9] or None),
            population=population,
            region=(row[11] or None) if len(row) > 11 else None,
            is_capital=_sql_bool(row[12]) if len(row) > 12 else False,
        )
    except (TypeError, ValueError):
        return None


def parse_map_sql(sql_content: str) -> list[MapVillage]:
    """Parse Travian x_world SQL INSERT statements into MapVillage rows."""
    villages: list[MapVillage] = []
    for raw_line in sql_content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("--"):
            continue
        match = _INSERT_PREFIX.search(line)
        if not match:
            continue
        for row in _split_sql_tuples(line[match.end():]):
            village = _village_from_sql_row(row)
            if village is not None and village.village_id > 0:
                villages.append(village)
    return villages


def field_id_to_coords(field_id: int, *, map_radius: int = 200) -> tuple[int, int]:
    """Convert Travian map field_id (d=...) into (x, y) coordinates."""
    span = 2 * int(map_radius) + 1
    zero = int(field_id) - 1
    row = zero // span
    col = zero % span
    return col - int(map_radius), int(map_radius) - row


def toroidal_distance(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    *,
    map_radius: int = 200,
) -> float:
    """Euclidean distance on a toroidal Travian map of coordinates [-R, +R]."""
    size = 2 * int(map_radius) + 1
    dx = abs(int(x1) - int(x2))
    dy = abs(int(y1) - int(y2))
    if size > 0:
        dx = min(dx, size - dx)
        dy = min(dy, size - dy)
    return math.hypot(dx, dy)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS map_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    village_count INTEGER NOT NULL,
    fetched_at REAL NOT NULL,
    UNIQUE(server, sha256)
);

CREATE TABLE IF NOT EXISTS village_snapshots (
    server TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    village_id INTEGER NOT NULL,
    field_id INTEGER NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    tribe_id INTEGER NOT NULL,
    village_name TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    player_name TEXT NOT NULL,
    alliance_id INTEGER,
    alliance_name TEXT,
    population INTEGER NOT NULL,
    is_capital INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (server, snapshot_date, village_id)
);

CREATE INDEX IF NOT EXISTS idx_village_snapshots_vid
    ON village_snapshots (server, village_id, snapshot_date);
CREATE INDEX IF NOT EXISTS idx_village_snapshots_player
    ON village_snapshots (server, snapshot_date, player_id);

CREATE TABLE IF NOT EXISTS dead_farm_targets (
    server TEXT NOT NULL,
    village_id INTEGER NOT NULL,
    x INTEGER NOT NULL,
    y INTEGER NOT NULL,
    tribe_id INTEGER NOT NULL DEFAULT 0,
    village_name TEXT NOT NULL DEFAULT '',
    player_id INTEGER NOT NULL DEFAULT 0,
    player_name TEXT NOT NULL DEFAULT '',
    alliance_id INTEGER,
    alliance_name TEXT,
    population INTEGER NOT NULL DEFAULT 0,
    inactive_days INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'candidate',
    farm_list_name TEXT NOT NULL DEFAULT '',
    slot_active INTEGER NOT NULL DEFAULT 0,
    wall_level INTEGER,
    residence_level INTEGER,
    palace_level INTEGER,
    command_center_level INTEGER,
    has_defenders INTEGER,
    defender_summary_json TEXT,
    resources_json TEXT,
    last_scout_at REAL,
    next_scout_after REAL,
    fail_reason TEXT,
    efficiency_ratio REAL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (server, village_id)
);

CREATE INDEX IF NOT EXISTS idx_dead_farm_targets_state
    ON dead_farm_targets (server, state);

CREATE TABLE IF NOT EXISTS scout_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    village_id INTEGER NOT NULL,
    report_id TEXT,
    scout_type TEXT NOT NULL,
    scout_sent INTEGER NOT NULL DEFAULT 0,
    scout_lost INTEGER NOT NULL DEFAULT 0,
    has_defenders INTEGER NOT NULL DEFAULT 0,
    defenders_json TEXT,
    wall_level INTEGER,
    residence_level INTEGER,
    palace_level INTEGER,
    command_center_level INTEGER,
    wood INTEGER,
    clay INTEGER,
    iron INTEGER,
    crop INTEGER,
    total_resources INTEGER,
    raw_summary TEXT,
    reported_at REAL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scout_reports_vid
    ON scout_reports (server, village_id, created_at);

CREATE TABLE IF NOT EXISTS raid_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    village_id INTEGER NOT NULL,
    farm_list_name TEXT NOT NULL DEFAULT '',
    source_village_id INTEGER,
    sent_troops_json TEXT,
    haul_wood INTEGER NOT NULL DEFAULT 0,
    haul_clay INTEGER NOT NULL DEFAULT 0,
    haul_iron INTEGER NOT NULL DEFAULT 0,
    haul_crop INTEGER NOT NULL DEFAULT 0,
    haul_total INTEGER NOT NULL DEFAULT 0,
    carry_capacity INTEGER NOT NULL DEFAULT 0,
    sword_color TEXT NOT NULL DEFAULT 'green',
    raided_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raid_history_vid_time
    ON raid_history (server, village_id, raided_at);

CREATE TABLE IF NOT EXISTS processed_scout_reports (
    server TEXT NOT NULL,
    report_id TEXT NOT NULL,
    target_village_id INTEGER,
    processed_at REAL NOT NULL,
    PRIMARY KEY (server, report_id)
);

CREATE TABLE IF NOT EXISTS catapult_missions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    target_village_id INTEGER NOT NULL,
    source_village_id INTEGER NOT NULL,
    target_x INTEGER NOT NULL,
    target_y INTEGER NOT NULL,
    building_type TEXT NOT NULL,
    building_gid INTEGER NOT NULL,
    initial_level INTEGER NOT NULL DEFAULT 0,
    result_level INTEGER,
    catapults_sent INTEGER NOT NULL DEFAULT 0,
    escort_unit TEXT NOT NULL DEFAULT '',
    escort_count INTEGER NOT NULL DEFAULT 0,
    sent_at REAL NOT NULL,
    eta_at REAL,
    status TEXT NOT NULL DEFAULT 'in_flight',
    report_id TEXT,
    note TEXT,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_catapult_missions_target
    ON catapult_missions (server, target_village_id, sent_at);
"""


class DeadFarmStore:
    """SQLite persistence for map.sql snapshots, dead-farm lifecycle, scouts, and 24h raid history."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def ingest_villages(
        self,
        server: str,
        snapshot_date: str,
        villages: list[MapVillage],
        *,
        sha256: str | None = None,
        fetched_at: float | None = None,
    ) -> IngestResult:
        """Store one day's village snapshot with SHA-256 deduplication."""
        now = time.time() if fetched_at is None else float(fetched_at)
        if sha256 is None:
            canonical = "\n".join(
                f"{v.village_id}:{v.x}:{v.y}:{v.player_id}:{v.population}"
                for v in sorted(villages, key=lambda item: item.village_id)
            )
            sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        with self._connect() as conn:
            existing = conn.execute(
                "SELECT snapshot_date, village_count FROM map_snapshots WHERE server = ? AND sha256 = ?",
                (server, sha256),
            ).fetchone()
            if existing is not None:
                return IngestResult(
                    server=server,
                    snapshot_date=str(existing["snapshot_date"]),
                    sha256=sha256,
                    village_count=int(existing["village_count"]),
                    deduplicated=True,
                )

            conn.execute(
                "DELETE FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                (server, snapshot_date),
            )
            conn.execute(
                "DELETE FROM map_snapshots WHERE server = ? AND snapshot_date = ?",
                (server, snapshot_date),
            )
            conn.execute(
                """
                INSERT INTO map_snapshots (server, snapshot_date, sha256, village_count, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (server, snapshot_date, sha256, len(villages), now),
            )
            conn.executemany(
                """
                INSERT OR REPLACE INTO village_snapshots (
                    server, snapshot_date, village_id, field_id, x, y, tribe_id,
                    village_name, player_id, player_name, alliance_id, alliance_name,
                    population, is_capital
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        server,
                        snapshot_date,
                        v.village_id,
                        v.field_id,
                        v.x,
                        v.y,
                        v.tribe_id,
                        v.village_name,
                        v.player_id,
                        v.player_name,
                        v.alliance_id,
                        v.alliance_name,
                        v.population,
                        1 if v.is_capital else 0,
                    )
                    for v in villages
                ],
            )
        return IngestResult(
            server=server,
            snapshot_date=snapshot_date,
            sha256=sha256,
            village_count=len(villages),
            deduplicated=False,
        )

    def ingest_map_sql(
        self,
        server: str,
        snapshot_date: str,
        sql_content: str,
        *,
        fetched_at: float | None = None,
    ) -> IngestResult:
        """Parse and ingest a raw map.sql text snapshot."""
        sha256 = hashlib.sha256(sql_content.encode("utf-8")).hexdigest()
        villages = parse_map_sql(sql_content)
        return self.ingest_villages(
            server,
            snapshot_date,
            villages,
            sha256=sha256,
            fetched_at=fetched_at,
        )

    def snapshot_dates(self, server: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT snapshot_date FROM village_snapshots WHERE server = ? ORDER BY snapshot_date ASC",
                (server,),
            ).fetchall()
        return [str(row["snapshot_date"]) for row in rows]

    def seed_from_directory(self, server: str, directory: Path | str) -> list[IngestResult]:
        """Import historical .sql / .sql.gz map snapshots from a directory."""
        base = Path(directory)
        if not base.is_dir():
            return []
        results: list[IngestResult] = []
        files = sorted(
            p for p in base.iterdir()
            if p.is_file() and (p.name.endswith(".sql") or p.name.endswith(".sql.gz"))
        )
        for path in files:
            match = _DATE_IN_NAME.search(path.name)
            if match:
                snap_date = match.group(1)
            else:
                snap_date = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
            text = decode_map_sql(path.read_bytes())
            results.append(self.ingest_map_sql(server, snap_date, text))
        return results

    def seed_from_json(self, server: str, json_path: Path | str) -> list[IngestResult]:
        """Import snapshots from a JSON file ({snapshot_date: [villages]} or list of {snapshot_date, villages})."""
        path = Path(json_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries: list[tuple[str, list[dict]]] = []
        if isinstance(payload, dict):
            if "snapshot_date" in payload and "villages" in payload:
                entries.append((str(payload["snapshot_date"]), list(payload["villages"])))
            else:
                for snap_date, villages in sorted(payload.items()):
                    if isinstance(villages, list):
                        entries.append((str(snap_date), villages))
        elif isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and "snapshot_date" in item and "villages" in item:
                    entries.append((str(item["snapshot_date"]), list(item["villages"])))

        results: list[IngestResult] = []
        for snap_date, raw_villages in entries:
            villages = [
                MapVillage(
                    field_id=int(v.get("field_id") or v.get("map_field_id") or 0),
                    x=int(v["x"]),
                    y=int(v["y"]),
                    tribe_id=int(v.get("tribe_id") or v.get("tid") or 0),
                    village_id=int(v["village_id"]),
                    village_name=str(v.get("village_name") or v.get("name") or ""),
                    player_id=int(v.get("player_id") or 0),
                    player_name=str(v.get("player_name") or ""),
                    alliance_id=(int(v["alliance_id"]) if v.get("alliance_id") else None),
                    alliance_name=(str(v["alliance_name"]) if v.get("alliance_name") else None),
                    population=int(v.get("population") or 0),
                    is_capital=bool(v.get("is_capital", False)),
                )
                for v in raw_villages
                if v.get("village_id") is not None
            ]
            results.append(self.ingest_villages(server, snap_date, villages))
        return results

    def seed_from_sqlite(self, server: str, source_db: Path | str) -> list[IngestResult]:
        """Import historical village snapshots from an exported SQLite database."""
        src = Path(source_db)
        if not src.is_file():
            return []
        conn = sqlite3.connect(src)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "village_snapshots" in tables:
                rows = conn.execute(
                    """
                    SELECT snapshot_date, village_id, field_id, x, y, tribe_id,
                           village_name, player_id, player_name, alliance_id,
                           alliance_name, population, is_capital
                    FROM village_snapshots
                    ORDER BY snapshot_date ASC
                    """
                ).fetchall()
            elif "map_sql_villages" in tables:
                rows = conn.execute(
                    """
                    SELECT snapshot_date, village_id,
                           COALESCE(map_field_id, 0) AS field_id, x, y,
                           COALESCE(tribe_id, 0) AS tribe_id,
                           COALESCE(village_name, '') AS village_name,
                           COALESCE(player_id, 0) AS player_id,
                           COALESCE(player_name, '') AS player_name,
                           alliance_id, alliance_name,
                           COALESCE(population, 0) AS population,
                           COALESCE(is_capital, 0) AS is_capital
                    FROM map_sql_villages
                    ORDER BY snapshot_date ASC
                    """
                ).fetchall()
            else:
                return []
        finally:
            conn.close()

        by_date: dict[str, list[MapVillage]] = {}
        for row in rows:
            snap_date = str(row["snapshot_date"])
            by_date.setdefault(snap_date, []).append(
                MapVillage(
                    field_id=int(row["field_id"]),
                    x=int(row["x"]),
                    y=int(row["y"]),
                    tribe_id=int(row["tribe_id"]),
                    village_id=int(row["village_id"]),
                    village_name=str(row["village_name"]),
                    player_id=int(row["player_id"]),
                    player_name=str(row["player_name"]),
                    alliance_id=(int(row["alliance_id"]) if row["alliance_id"] is not None else None),
                    alliance_name=(str(row["alliance_name"]) if row["alliance_name"] is not None else None),
                    population=int(row["population"]),
                    is_capital=bool(row["is_capital"]),
                )
            )
        return [
            self.ingest_villages(server, snap_date, villages)
            for snap_date, villages in sorted(by_date.items())
        ]

    def detect_dead_farms(
        self,
        server: str,
        *,
        origin: tuple[int, int] = (0, 0),
        inactive_days: int = 3,
        max_distance: float = 100.0,
        min_population: int = 1,
        max_population: int = 0,
        own_player_ids: Iterable[int] = (),
        own_player_names: Iterable[str] = (),
        excluded_alliance_ids: Iterable[int] = (),
        excluded_alliance_names: Iterable[str] = (),
        excluded_player_ids: Iterable[int] = (),
        excluded_player_names: Iterable[str] = (),
        excluded_coords: Iterable[tuple[int, int]] = (),
        exclude_natars: bool = True,
        require_player_inactive: bool = True,
        map_radius: int = 200,
    ) -> list[DeadFarmCandidate]:
        """Return villages whose population stayed unchanged across >= inactive_days snapshots."""
        needed = max(2, int(inactive_days))
        dates = self.snapshot_dates(server)
        if len(dates) < needed:
            return []
        window_dates = dates[-needed:]
        latest_date = window_dates[-1]

        excluded_pids = {int(pid) for pid in own_player_ids} | {int(pid) for pid in excluded_player_ids}
        excluded_pnames = {str(n).strip().lower() for n in own_player_names if str(n).strip()} | {
            str(n).strip().lower() for n in excluded_player_names if str(n).strip()
        }
        excluded_aids = {int(aid) for aid in excluded_alliance_ids}
        excluded_anames = {str(n).strip().lower() for n in excluded_alliance_names if str(n).strip()}
        excluded_xy = {(int(x), int(y)) for x, y in excluded_coords}

        placeholders = ",".join("?" for _ in window_dates)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT snapshot_date, village_id, x, y, tribe_id, village_name,
                       player_id, player_name, alliance_id, alliance_name, population
                FROM village_snapshots
                WHERE server = ? AND snapshot_date IN ({placeholders})
                ORDER BY snapshot_date ASC
                """,
                [server, *window_dates],
            ).fetchall()

        village_pops: dict[int, dict[str, int]] = {}
        latest_village: dict[int, sqlite3.Row] = {}
        player_date_pop: dict[int, dict[str, int]] = {}

        for row in rows:
            snap_date = str(row["snapshot_date"])
            vid = int(row["village_id"])
            pid = int(row["player_id"])
            pop = int(row["population"])
            village_pops.setdefault(vid, {})[snap_date] = pop
            if snap_date == latest_date:
                latest_village[vid] = row
            player_date_pop.setdefault(pid, {})[snap_date] = (
                player_date_pop.get(pid, {}).get(snap_date, 0) + pop
            )

        candidates: list[DeadFarmCandidate] = []
        ox, oy = int(origin[0]), int(origin[1])

        for vid, latest in latest_village.items():
            history = village_pops.get(vid, {})
            if len(history) < needed:
                continue
            pops = [history[d] for d in window_dates]
            if len(set(pops)) != 1:
                continue

            pid = int(latest["player_id"])
            if require_player_inactive:
                p_hist = player_date_pop.get(pid, {})
                if len(p_hist) < needed:
                    continue
                if len({p_hist[d] for d in window_dates}) != 1:
                    continue

            tribe_id = int(latest["tribe_id"])
            from travian.modules.target_admission import TargetAdmissionPolicy
            if TargetAdmissionPolicy(exclude_natars=exclude_natars).decide(
                owner={"player_id": pid, "player_name": str(latest["player_name"] or ""),
                       "tribe_id": tribe_id},
                operation="add",
            ).blocked:
                continue

            pname = str(latest["player_name"] or "")
            aid = int(latest["alliance_id"]) if latest["alliance_id"] is not None else None
            aname = str(latest["alliance_name"]) if latest["alliance_name"] is not None else None
            if pid in excluded_pids or pname.strip().lower() in excluded_pnames:
                continue
            if aid is not None and aid in excluded_aids:
                continue
            if aname and aname.strip().lower() in excluded_anames:
                continue

            x, y = int(latest["x"]), int(latest["y"])
            if (x, y) in excluded_xy:
                continue

            pop = int(latest["population"])
            if pop < min_population:
                continue
            if max_population > 0 and pop > max_population:
                continue

            dist = toroidal_distance(ox, oy, x, y, map_radius=map_radius)
            if max_distance > 0 and dist > max_distance:
                continue

            candidates.append(
                DeadFarmCandidate(
                    village_id=vid,
                    x=x,
                    y=y,
                    tribe_id=tribe_id,
                    village_name=str(latest["village_name"] or ""),
                    player_id=pid,
                    player_name=pname,
                    alliance_id=aid,
                    alliance_name=aname,
                    population=pop,
                    inactive_days=needed,
                    distance=round(dist, 3),
                )
            )

        candidates.sort(key=lambda item: (item.distance, item.village_id))
        return candidates

    def upsert_candidate(
        self,
        server: str,
        candidate: DeadFarmCandidate,
        *,
        pending_list_name: str = "auto-dead-pending",
        now: float | None = None,
    ) -> dict:
        """Insert a newly discovered dead farm as inactive candidate, or refresh metadata."""
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM dead_farm_targets WHERE server = ? AND village_id = ?",
                (server, candidate.village_id),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO dead_farm_targets (
                        server, village_id, x, y, tribe_id, village_name,
                        player_id, player_name, alliance_id, alliance_name,
                        population, inactive_days, state, farm_list_name,
                        slot_active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'candidate', ?, 0, ?)
                    """,
                    (
                        server,
                        candidate.village_id,
                        candidate.x,
                        candidate.y,
                        candidate.tribe_id,
                        candidate.village_name,
                        candidate.player_id,
                        candidate.player_name,
                        candidate.alliance_id,
                        candidate.alliance_name,
                        candidate.population,
                        candidate.inactive_days,
                        pending_list_name,
                        ts,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE dead_farm_targets
                    SET x = ?, y = ?, tribe_id = ?, village_name = ?,
                        player_id = ?, player_name = ?, alliance_id = ?, alliance_name = ?,
                        population = ?, inactive_days = ?, updated_at = ?
                    WHERE server = ? AND village_id = ?
                    """,
                    (
                        candidate.x,
                        candidate.y,
                        candidate.tribe_id,
                        candidate.village_name,
                        candidate.player_id,
                        candidate.player_name,
                        candidate.alliance_id,
                        candidate.alliance_name,
                        candidate.population,
                        candidate.inactive_days,
                        ts,
                        server,
                        candidate.village_id,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM dead_farm_targets WHERE server = ? AND village_id = ?",
                (server, candidate.village_id),
            ).fetchone()
        return dict(row)

    def get_target(self, server: str, village_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM dead_farm_targets WHERE server = ? AND village_id = ?",
                (server, village_id),
            ).fetchone()
        return dict(row) if row is not None else None


    def latest_villages_by_ids(self, server: str, village_ids: list[int] | set[int]) -> dict[int, dict]:
        """Look up village rows from the latest map snapshot for the given village_ids."""
        ids = sorted({int(v) for v in village_ids if v is not None})
        if not ids:
            return {}
        dates = self.snapshot_dates(server)
        if not dates:
            return {}
        latest = dates[-1]
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT village_id, x, y, tribe_id, village_name, player_id, player_name,
                       alliance_id, alliance_name, population, is_capital
                FROM village_snapshots
                WHERE server = ? AND snapshot_date = ? AND village_id IN ({placeholders})
                """,
                [server, latest, *ids],
            ).fetchall()
        return {int(r["village_id"]): dict(r) for r in rows}

    def own_alliance(
        self,
        server: str,
        *,
        own_village_ids: Iterable[int] = (),
        own_player_ids: Iterable[int] = (),
    ) -> dict:
        """Resolve our own player ids and alliance (id + tag) from the latest map.sql snapshot.

        Uses our own village ids (game state / bot config) and, as a fallback, our own player ids,
        so the answer follows alliance changes on every new daily snapshot.
        Returns {"player_ids": set[int], "alliance_ids": set[int], "alliance_names": set[str]}.
        """
        out = {"player_ids": set(), "alliance_ids": set(), "alliance_names": set()}
        vids = sorted({int(v) for v in own_village_ids if v is not None})
        pids = sorted({int(v) for v in own_player_ids if v is not None})
        dates = self.snapshot_dates(server)
        if not dates or (not vids and not pids):
            out["player_ids"] |= set(pids)
            return out
        latest = dates[-1]
        rows = []
        with self._connect() as conn:
            if vids:
                ph = ",".join("?" for _ in vids)
                rows += conn.execute(
                    f"SELECT player_id, alliance_id, alliance_name FROM village_snapshots "
                    f"WHERE server = ? AND snapshot_date = ? AND village_id IN ({ph})",
                    [server, latest, *vids],
                ).fetchall()
            found_pids = {int(r["player_id"]) for r in rows if r["player_id"] is not None} | set(pids)
            if found_pids:
                ph = ",".join("?" for _ in found_pids)
                rows += conn.execute(
                    f"SELECT player_id, alliance_id, alliance_name FROM village_snapshots "
                    f"WHERE server = ? AND snapshot_date = ? AND player_id IN ({ph})",
                    [server, latest, *sorted(found_pids)],
                ).fetchall()
        out["player_ids"] |= found_pids
        for r in rows:
            if r["alliance_id"] is not None and int(r["alliance_id"]) > 0:
                out["alliance_ids"].add(int(r["alliance_id"]))
            if r["alliance_name"] and str(r["alliance_name"]).strip():
                out["alliance_names"].add(str(r["alliance_name"]).strip())
        return out

    def refresh_target_owners_from_latest(self, server: str) -> int:
        """Copy current owner/alliance from the latest map snapshot into every dead_farm_targets row.

        Existing rows keep the owner/alliance seen when they were discovered (rediscovery skips
        coordinates already present), so a target whose owner later joined our alliance would
        otherwise keep a stale alliance and slip past the own-alliance exclusion.
        """
        dates = self.snapshot_dates(server)
        if not dates:
            return 0
        latest = dates[-1]
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE dead_farm_targets
                SET player_id = COALESCE((SELECT v.player_id FROM village_snapshots v
                        WHERE v.server = dead_farm_targets.server AND v.snapshot_date = ?
                          AND v.village_id = dead_farm_targets.village_id), player_id),
                    player_name = COALESCE((SELECT v.player_name FROM village_snapshots v
                        WHERE v.server = dead_farm_targets.server AND v.snapshot_date = ?
                          AND v.village_id = dead_farm_targets.village_id), player_name),
                    alliance_id = (SELECT v.alliance_id FROM village_snapshots v
                        WHERE v.server = dead_farm_targets.server AND v.snapshot_date = ?
                          AND v.village_id = dead_farm_targets.village_id),
                    alliance_name = (SELECT v.alliance_name FROM village_snapshots v
                        WHERE v.server = dead_farm_targets.server AND v.snapshot_date = ?
                          AND v.village_id = dead_farm_targets.village_id)
                WHERE server = ? AND EXISTS (SELECT 1 FROM village_snapshots v
                        WHERE v.server = dead_farm_targets.server AND v.snapshot_date = ?
                          AND v.village_id = dead_farm_targets.village_id)
                """,
                (latest, latest, latest, latest, server, latest),
            )
            return int(cur.rowcount or 0)

    def latest_village_owners_by_coord(self, server: str) -> dict[tuple[int, int], dict]:
        """(x, y) -> owner/alliance row from the latest map snapshot."""
        dates = self.snapshot_dates(server)
        if not dates:
            return {}
        latest = dates[-1]
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT village_id, x, y, player_id, player_name, alliance_id, alliance_name "
                "FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                (server, latest),
            ).fetchall()
        return {(int(r["x"]), int(r["y"])): dict(r) for r in rows}

    def is_scout_report_processed(self, server: str, report_id: str) -> bool:
        """Return True if this scout report_id has already been ingested."""
        rid = str(report_id or "").strip()
        if not rid:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM processed_scout_reports WHERE server = ? AND report_id = ?",
                (server, rid),
            ).fetchone()
        return row is not None

    def mark_scout_report_processed(
        self,
        server: str,
        report_id: str,
        *,
        target_village_id: int | None = None,
        now: float | None = None,
    ) -> None:
        """Record a scout report_id as processed for idempotency."""
        rid = str(report_id or "").strip()
        if not rid:
            return
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO processed_scout_reports (server, report_id, target_village_id, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (server, rid, int(target_village_id) if target_village_id is not None else None, ts),
            )

    def list_targets(self, server: str, *, state: str | None = None) -> list[dict]:
        with self._connect() as conn:
            if state is not None:
                rows = conn.execute(
                    "SELECT * FROM dead_farm_targets WHERE server = ? AND state = ? ORDER BY village_id ASC",
                    (server, state),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM dead_farm_targets WHERE server = ? ORDER BY village_id ASC",
                    (server,),
                ).fetchall()
        out = [dict(row) for row in rows]
        # Report-observed owners newer than the daily snapshot (e.g. Natars village conquered by ASI).
        try:
            from travian.modules.farm_owner_reports import effective_owners
            owners = effective_owners(self.db_path, server)
            for t in out:
                o = owners.get(int(t["village_id"]))
                if o and o.get("owner_source") == "report":
                    t["player_id"] = o.get("player_id")
                    t["player_name"] = o.get("player_name") or ""
                    t["alliance_id"] = o.get("alliance_id")
                    t["alliance_name"] = o.get("alliance_name") or ""
        except Exception:
            pass
        return out

    def update_target(self, server: str, village_id: int, **fields) -> dict | None:
        if not fields:
            return self.get_target(server, village_id)
        allowed_cols = {
            "state",
            "farm_list_name",
            "slot_active",
            "wall_level",
            "residence_level",
            "palace_level",
            "command_center_level",
            "has_defenders",
            "defender_summary_json",
            "resources_json",
            "last_scout_at",
            "next_scout_after",
            "fail_reason",
            "efficiency_ratio",
            "updated_at",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed_cols}
        if not filtered:
            return self.get_target(server, village_id)
        filtered.setdefault("updated_at", time.time())
        set_clause = ", ".join(f"{col} = ?" for col in filtered)
        values = [*filtered.values(), server, village_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE dead_farm_targets SET {set_clause} WHERE server = ? AND village_id = ?",
                values,
            )
            row = conn.execute(
                "SELECT * FROM dead_farm_targets WHERE server = ? AND village_id = ?",
                (server, village_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def record_scout_report(
        self,
        server: str,
        village_id: int,
        *,
        scout_type: str,
        scout_sent: int = 0,
        scout_lost: int = 0,
        has_defenders: bool = False,
        defenders: dict[str, int] | None = None,
        wall_level: int | None = None,
        residence_level: int | None = None,
        palace_level: int | None = None,
        command_center_level: int | None = None,
        wood: int | None = None,
        clay: int | None = None,
        iron: int | None = None,
        crop: int | None = None,
        total_resources: int | None = None,
        report_id: str | None = None,
        raw_summary: str | None = None,
        reported_at: float | None = None,
        created_at: float | None = None,
    ) -> int:
        ts = time.time() if created_at is None else float(created_at)
        rid_clean = str(report_id or "").strip() or None
        with self._connect() as conn:
            if rid_clean is not None:
                existing = conn.execute(
                    "SELECT id FROM scout_reports WHERE server = ? AND village_id = ? AND report_id = ? LIMIT 1",
                    (server, village_id, rid_clean),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO scout_reports (
                    server, village_id, report_id, scout_type, scout_sent, scout_lost,
                    has_defenders, defenders_json, wall_level, residence_level,
                    palace_level, command_center_level, wood, clay, iron, crop,
                    total_resources, raw_summary, reported_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    server,
                    village_id,
                    report_id,
                    scout_type,
                    int(scout_sent),
                    int(scout_lost),
                    1 if has_defenders else 0,
                    json.dumps(defenders or {}, sort_keys=True),
                    wall_level,
                    residence_level,
                    palace_level,
                    command_center_level,
                    wood,
                    clay,
                    iron,
                    crop,
                    total_resources,
                    raw_summary,
                    reported_at,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def record_raid(
        self,
        server: str,
        village_id: int,
        *,
        haul_wood: int = 0,
        haul_clay: int = 0,
        haul_iron: int = 0,
        haul_crop: int = 0,
        haul_total: int | None = None,
        carry_capacity: int = 0,
        sword_color: str = "green",
        farm_list_name: str = "",
        source_village_id: int | None = None,
        sent_troops: dict[str, int] | None = None,
        raided_at: float | None = None,
    ) -> int:
        """Record one raid outcome for both lastRaid safety checks and 24h rolling haul metrics."""
        ts = time.time() if raided_at is None else float(raided_at)
        total = (
            int(haul_total)
            if haul_total is not None
            else int(haul_wood) + int(haul_clay) + int(haul_iron) + int(haul_crop)
        )
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO raid_history (
                    server, village_id, farm_list_name, source_village_id,
                    sent_troops_json, haul_wood, haul_clay, haul_iron, haul_crop,
                    haul_total, carry_capacity, sword_color, raided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    server,
                    village_id,
                    farm_list_name,
                    source_village_id,
                    json.dumps(sent_troops or {}, sort_keys=True),
                    int(haul_wood),
                    int(haul_clay),
                    int(haul_iron),
                    int(haul_crop),
                    total,
                    int(carry_capacity),
                    str(sword_color).lower(),
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def record_raid_report(
        self,
        server: str,
        village_id: int,
        report_id: str | None,
        *,
        haul_total: int,
        carry_capacity: int,
        sword_color: str,
        farm_list_name: str = "",
        source_village_id: int | None = None,
        sent_troops: dict | None = None,
        raided_at: float | None = None,
        legacy_key: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically record one battle report, deduplicated by its game report ID across all lists."""
        ts = time.time() if now is None else float(now)
        at = ts if raided_at is None else float(raided_at)
        rid = str(report_id or "").strip()
        keys = [k for k in ((f"raid:{rid}" if rid else None), (f"raid_report:{rid}" if rid else None)) if k]
        if not rid and legacy_key:
            keys.append(legacy_key)
        sword = str(sword_color).lower()
        with self._connect() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS collected_raid_reports (
                    server TEXT NOT NULL,
                    report_id TEXT NOT NULL,
                    village_id INTEGER NOT NULL,
                    raid_history_id INTEGER,
                    collected_at REAL NOT NULL,
                    PRIMARY KEY (server, report_id)
                )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collected_raid_history ON collected_raid_reports(server, raid_history_id)"
            )
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if rid:
                row = conn.execute(
                    "SELECT 1 FROM collected_raid_reports WHERE server=? AND report_id=?", (server, rid)
                ).fetchone()
                if row:
                    return False
            for k in keys + ([legacy_key] if legacy_key else []):
                row = conn.execute(
                    "SELECT 1 FROM processed_scout_reports WHERE server=? AND report_id=?", (server, k)
                ).fetchone()
                if row:
                    if rid:
                        conn.execute(
                            "INSERT OR IGNORE INTO collected_raid_reports(server,report_id,village_id,collected_at) "
                            "VALUES (?,?,?,?)", (server, rid, int(village_id), ts))
                    return False
            dup = None
            if raided_at is not None:
                dup = conn.execute(
                    """SELECT h.id FROM raid_history h
                       WHERE h.server=? AND h.village_id=? AND h.raided_at=? AND h.haul_total=? AND h.sword_color=?
                         AND NOT EXISTS (SELECT 1 FROM collected_raid_reports c
                                         WHERE c.server=h.server AND c.raid_history_id=h.id)
                       LIMIT 1""",
                    (server, int(village_id), at, max(0, int(haul_total)), sword),
                ).fetchone()
            history_id = int(dup[0]) if dup else None
            inserted = history_id is None
            if inserted:
                cur = conn.execute(
                    """INSERT INTO raid_history
                       (server,village_id,farm_list_name,source_village_id,sent_troops_json,
                        haul_total,carry_capacity,sword_color,raided_at)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (server, int(village_id), farm_list_name,
                     int(source_village_id) if source_village_id is not None else None,
                     json.dumps(sent_troops or {}, sort_keys=True), max(0, int(haul_total)),
                     max(0, int(carry_capacity or 0)), sword, at),
                )
                history_id = int(cur.lastrowid)
            if rid:
                conn.execute(
                    "INSERT INTO collected_raid_reports(server,report_id,village_id,raid_history_id,collected_at) "
                    "VALUES (?,?,?,?,?)", (server, rid, int(village_id), history_id, ts))
            for k in set([x for x in ((f"raid:{rid}" if rid else None), legacy_key) if x]):
                conn.execute(
                    "INSERT OR IGNORE INTO processed_scout_reports(server,report_id,target_village_id,processed_at) "
                    "VALUES (?,?,?,?)", (server, k, int(village_id), ts))
            return inserted

    def raid_sword_summary(self, server: str) -> dict[int, dict]:
        """Per target: latest recorded raid sword, and whether any green raid brought loot.

        confirmed_green_haul means at least one green (no-loss) raid returned resources,
        i.e. the target proved empty and productive.
        """
        out: dict[int, dict] = {}
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT village_id, sword_color, haul_total, raided_at, id, carry_capacity
                FROM raid_history
                WHERE server = ?
                ORDER BY village_id ASC, raided_at ASC, id ASC
                """,
                (server,),
            ).fetchall()
        seen_game_raids: set[tuple] = set()
        for r in rows:
            vid = int(r["village_id"])
            sword = str(r["sword_color"] or "").lower()
            raided_at = float(r["raided_at"] or 0)
            if raided_at == int(raided_at):
                # Whole-second timestamps are the game's own raid time (slot lastRaid), so the
                # same target listed on several lists yields identical rows for one raid.
                # Report-overview rows are stamped with the fractional cycle time instead.
                sig = (vid, raided_at, sword, int(r["haul_total"] or 0), int(r["carry_capacity"] or 0))
                if sig in seen_game_raids:
                    continue
                seen_game_raids.add(sig)
            item = out.setdefault(
                vid,
                {"latest_sword": None, "confirmed_green_haul": False, "raids": 0, "trailing_green_zero": 0, "last_raid_at": None},
            )
            item["latest_sword"] = sword
            item["last_raid_at"] = float(r["raided_at"] or 0)
            item["raids"] += 1
            if sword == "green" and int(r["haul_total"] or 0) == 0 and int(r["carry_capacity"] or 0) > 0:
                item["trailing_green_zero"] += 1
            else:
                item["trailing_green_zero"] = 0
            if sword == "green" and int(r["haul_total"] or 0) > 0:
                item["confirmed_green_haul"] = True
        return out

    def trailing_green_zero_since(
        self,
        server: str,
        village_id: int,
        since_ts: float,
    ) -> int:
        """Count trailing consecutive green zero-haul raids strictly after since_ts.

        Uses the same whole-second game-time deduplication as raid_history_summary so
        duplicate rows from multiple farm lists never inflate the streak.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sword_color, haul_total, raided_at, carry_capacity
                FROM raid_history
                WHERE server = ? AND village_id = ? AND raided_at > ?
                ORDER BY raided_at ASC, id ASC
                """,
                (server, int(village_id), float(since_ts)),
            ).fetchall()
        seen_game_raids: set[tuple] = set()
        streak = 0
        for r in rows:
            sword = str(r["sword_color"] or "").lower()
            raided_at = float(r["raided_at"] or 0)
            haul_total = int(r["haul_total"] or 0)
            carry = int(r["carry_capacity"] or 0)
            if raided_at == int(raided_at):
                sig = (raided_at, sword, haul_total, carry)
                if sig in seen_game_raids:
                    continue
                seen_game_raids.add(sig)
            if sword == "green" and haul_total == 0 and carry > 0:
                streak += 1
            else:
                streak = 0
        return streak

    def villages_with_positive_wci_haul(self, server: str) -> set[int]:
        """Return village_ids with any recorded wood/clay/iron loot (excluding crop-only)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT village_id
                FROM raid_history
                WHERE server = ? AND (haul_wood + haul_clay + haul_iron) > 0
                """,
                (server,),
            ).fetchall()
        return {int(r[0]) for r in rows}

    def get_raid_metrics(
        self,
        server: str,
        village_id: int,
        *,
        window_hours: float = 24.0,
        now: float | None = None,
    ) -> RaidMetrics:
        """Compute rolling 24h total/average haul alongside latest raid safety status."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0.0, float(window_hours)) * 3600.0
        with self._connect() as conn:
            window_rows = conn.execute(
                """
                SELECT haul_total, carry_capacity, sword_color, raided_at
                FROM raid_history
                WHERE server = ? AND village_id = ? AND raided_at >= ? AND raided_at <= ?
                ORDER BY raided_at ASC
                """,
                (server, village_id, cutoff, ts),
            ).fetchall()
            latest = conn.execute(
                """
                SELECT haul_total, carry_capacity, sword_color, raided_at
                FROM raid_history
                WHERE server = ? AND village_id = ? AND raided_at <= ?
                ORDER BY raided_at DESC, id DESC
                LIMIT 1
                """,
                (server, village_id, ts),
            ).fetchone()

        raid_count = len(window_rows)
        total_haul = sum(int(r["haul_total"]) for r in window_rows)
        avg_haul = (total_haul / raid_count) if raid_count else 0.0
        fill_ratios = [
            min(1.0, int(r["haul_total"]) / int(r["carry_capacity"]))
            for r in window_rows
            if int(r["carry_capacity"]) > 0
        ]
        avg_fill = (sum(fill_ratios) / len(fill_ratios)) if fill_ratios else None
        any_danger = any(str(r["sword_color"]).lower() in {"red", "yellow"} for r in window_rows)

        last_fill = None
        if latest is not None and int(latest["carry_capacity"]) > 0:
            last_fill = min(1.0, int(latest["haul_total"]) / int(latest["carry_capacity"]))

        steady_haul = None
        if raid_count >= 2:
            # Use the most recent up to 5 post-initial raids so a drained village shrinks
            # immediately rather than staying inflated by earlier stockpile-sweep waves.
            recent_later = [int(r["haul_total"]) for r in window_rows[1:][-5:]]
            later = sorted(recent_later)
            mid = len(later) // 2
            steady_haul = float(later[mid]) if len(later) % 2 else (later[mid - 1] + later[mid]) / 2.0

        recent_fills = [
            min(1.0, int(r["haul_total"]) / int(r["carry_capacity"]))
            for r in window_rows[-5:]
            if int(r["carry_capacity"]) > 0
        ]
        recent_avg_fill = (sum(recent_fills) / len(recent_fills)) if recent_fills else None
        recent_full_streak = 0
        for r in reversed(window_rows[-10:]):
            cap = int(r["carry_capacity"])
            sw = str(r["sword_color"]).lower()
            if sw == "green" and cap > 0 and (int(r["haul_total"]) / cap) >= 0.95:
                recent_full_streak += 1
            else:
                break

        return RaidMetrics(
            village_id=village_id,
            window_hours=float(window_hours),
            raid_count=raid_count,
            steady_haul=(round(steady_haul, 2) if steady_haul is not None else None),
            recent_avg_fill_ratio=(round(recent_avg_fill, 4) if recent_avg_fill is not None else None),
            recent_full_streak=recent_full_streak,
            total_haul=total_haul,
            avg_haul=round(avg_haul, 2),
            avg_fill_ratio=(round(avg_fill, 4) if avg_fill is not None else None),
            any_red_or_yellow=any_danger,
            last_raid_at=(float(latest["raided_at"]) if latest is not None else None),
            last_raid_haul=(int(latest["haul_total"]) if latest is not None else None),
            last_raid_capacity=(int(latest["carry_capacity"]) if latest is not None else None),
            last_raid_fill_ratio=(round(last_fill, 4) if last_fill is not None else None),
            last_raid_sword=(str(latest["sword_color"]) if latest is not None else None),
        )

    def record_catapult_mission(
        self,
        server: str,
        *,
        target_village_id: int,
        source_village_id: int,
        target_x: int,
        target_y: int,
        building_type: str,
        building_gid: int,
        initial_level: int,
        catapults_sent: int,
        escort_unit: str,
        escort_count: int,
        sent_at: float | None = None,
        eta_at: float | None = None,
        status: str = "in_flight",
        note: str | None = None,
    ) -> int:
        ts = time.time() if sent_at is None else float(sent_at)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO catapult_missions (
                    server, target_village_id, source_village_id, target_x, target_y,
                    building_type, building_gid, initial_level, catapults_sent,
                    escort_unit, escort_count, sent_at, eta_at, status, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    server,
                    int(target_village_id),
                    int(source_village_id),
                    int(target_x),
                    int(target_y),
                    str(building_type),
                    int(building_gid),
                    int(initial_level),
                    int(catapults_sent),
                    str(escort_unit),
                    int(escort_count),
                    ts,
                    (float(eta_at) if eta_at is not None else None),
                    str(status),
                    note,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def active_or_recent_catapult_target_ids(
        self,
        server: str,
        *,
        cooldown_hours: float = 24.0,
        now: float | None = None,
        building_types: tuple[str, ...] | list[str] | set[str] | None = None,
    ) -> set[int]:
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0.0, float(cooldown_hours)) * 3600.0
        btypes = tuple(sorted({str(b).strip().lower() for b in (building_types or ()) if str(b).strip()}))
        with self._connect() as conn:
            if btypes:
                ph = ",".join("?" for _ in btypes)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT target_village_id
                    FROM catapult_missions
                    WHERE server = ?
                      AND (status = 'in_flight' OR (sent_at >= ? AND LOWER(building_type) IN ({ph})))
                    """,
                    (server, cutoff, *btypes),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT DISTINCT target_village_id
                    FROM catapult_missions
                    WHERE server = ?
                      AND (status = 'in_flight' OR sent_at >= ?)
                    """,
                    (server, cutoff),
                ).fetchall()
        return {int(r["target_village_id"]) for r in rows}

    def list_catapult_missions(
        self,
        server: str,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM catapult_missions
                    WHERE server = ? AND status = ?
                    ORDER BY sent_at DESC LIMIT ?
                    """,
                    (server, status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM catapult_missions
                    WHERE server = ?
                    ORDER BY sent_at DESC LIMIT ?
                    """,
                    (server, int(limit)),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_catapult_missions_needing_reports(
        self,
        server: str,
        *,
        now: float | None = None,
        lookahead_seconds: float = 300.0,
        max_age_hours: float = 72.0,
        limit: int = 50,
    ) -> list[dict]:
        """Return in-flight (near/past ETA) and awaiting_rescout (report_id IS NULL) missions."""
        ts = time.time() if now is None else float(now)
        eta_cutoff = ts + max(0.0, float(lookahead_seconds))
        age_cutoff = ts - max(0.0, float(max_age_hours)) * 3600.0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM catapult_missions
                WHERE server = ?
                  AND (
                      (status = 'in_flight' AND (eta_at IS NULL OR eta_at <= ?))
                      OR (status = 'awaiting_rescout' AND (report_id IS NULL OR report_id = '') AND sent_at >= ?)
                  )
                ORDER BY COALESCE(eta_at, sent_at) ASC
                LIMIT ?
                """,
                (server, eta_cutoff, age_cutoff, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def complete_catapult_mission(
        self,
        server: str,
        *,
        target_village_id: int,
        building_type: str | None = None,
        result_level: int | None = None,
        status: str = "completed",
        report_id: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            if building_type:
                cur = conn.execute(
                    """
                    UPDATE catapult_missions
                    SET status = ?, result_level = COALESCE(?, result_level),
                        report_id = COALESCE(?, report_id), updated_at = ?
                    WHERE server = ? AND target_village_id = ? AND building_type = ?
                      AND status IN ('in_flight', 'awaiting_rescout')
                    """,
                    (status, result_level, report_id, ts, server, int(target_village_id), str(building_type)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE catapult_missions
                    SET status = ?, result_level = COALESCE(?, result_level),
                        report_id = COALESCE(?, report_id), updated_at = ?
                    WHERE server = ? AND target_village_id = ?
                      AND status IN ('in_flight', 'awaiting_rescout')
                    """,
                    (status, result_level, report_id, ts, server, int(target_village_id)),
                )
            return int(cur.rowcount)

    def set_catapult_mission_note(
        self,
        server: str,
        *,
        target_village_id: int,
        building_type: str,
        report_id: str | None,
        note: str,
    ) -> int:
        """Attach a note to the mission(s) of this target/building closed by this report."""
        with self._connect() as conn:
            if report_id:
                cur = conn.execute(
                    """
                    UPDATE catapult_missions SET note = ?
                    WHERE server = ? AND target_village_id = ? AND building_type = ? AND report_id = ?
                    """,
                    (str(note), server, int(target_village_id), str(building_type), str(report_id)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE catapult_missions SET note = ?
                    WHERE server = ? AND target_village_id = ? AND building_type = ?
                      AND status IN ('completed', 'partial')
                    """,
                    (str(note), server, int(target_village_id), str(building_type)),
                )
            return int(cur.rowcount)

    def expire_past_eta_catapult_missions(
        self,
        server: str,
        *,
        grace_seconds: float = 1800.0,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE catapult_missions
                SET status = 'awaiting_rescout', updated_at = ?
                WHERE server = ? AND status = 'in_flight'
                  AND eta_at IS NOT NULL AND (eta_at + ?) < ?
                """,
                (ts, server, float(grace_seconds), ts),
            )
            return int(cur.rowcount)

    def latest_defense_scout_times(
        self,
        server: str,
        village_ids: list[int] | set[int] | None = None,
    ) -> dict[int, float]:
        """Return {village_id: epoch_ts} for the newest defense/building scout report per village.

        Resource-only scouts do not report building levels or passive defenses, so they are
        excluded here and never refresh catapult targeting freshness.
        """
        base_filter = (
            "AND (scout_type IN ('defense', 'both') "
            "OR wall_level IS NOT NULL "
            "OR residence_level IS NOT NULL "
            "OR palace_level IS NOT NULL "
            "OR command_center_level IS NOT NULL) "
        )
        if village_ids is not None:
            ids = sorted({int(v) for v in village_ids})
            if not ids:
                return {}
            placeholders = ",".join("?" for _ in ids)
            sql = (
                "SELECT village_id, MAX(COALESCE(reported_at, created_at)) AS ts "
                "FROM scout_reports "
                f"WHERE server = ? AND village_id IN ({placeholders}) "
                + base_filter
                + "GROUP BY village_id"
            )
            params: tuple = (server, *ids)
        else:
            sql = (
                "SELECT village_id, MAX(COALESCE(reported_at, created_at)) AS ts "
                "FROM scout_reports "
                "WHERE server = ? "
                + base_filter
                + "GROUP BY village_id"
            )
            params = (server,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: dict[int, float] = {}
        for r in rows:
            if r["ts"] is not None:
                out[int(r["village_id"])] = float(r["ts"])
        return out

    def latest_resource_scout_timestamps(
        self,
        server: str,
        village_ids: list[int] | set[int] | None = None,
    ) -> dict[int, float]:
        """Return {village_id: epoch_ts} for the newest resource scout report."""
        base_filter = (
            "AND (scout_type IN ('resources', 'both') "
            "OR wood IS NOT NULL OR clay IS NOT NULL OR iron IS NOT NULL OR crop IS NOT NULL) "
        )
        if village_ids is not None:
            ids = sorted({int(v) for v in village_ids})
            if not ids:
                return {}
            placeholders = ",".join("?" for _ in ids)
            sql = (
                "SELECT village_id, MAX(COALESCE(reported_at, created_at)) AS ts "
                "FROM scout_reports "
                f"WHERE server = ? AND village_id IN ({placeholders}) "
                + base_filter
                + "GROUP BY village_id"
            )
            params: tuple = (server, *ids)
        else:
            sql = (
                "SELECT village_id, MAX(COALESCE(reported_at, created_at)) AS ts "
                "FROM scout_reports "
                "WHERE server = ? "
                + base_filter
                + "GROUP BY village_id"
            )
            params = (server,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: dict[int, float] = {}
        for r in rows:
            if r["ts"] is not None:
                out[int(r["village_id"])] = float(r["ts"])
        return out

    def latest_defense_scout_status(
        self,
        server: str,
        village_ids: list[int] | set[int] | None = None,
    ) -> dict[int, tuple[float, int | None]]:
        """Return {village_id: (epoch_ts, has_defenders)} for the newest defense/building scout report."""
        base_filter = (
            "AND (scout_type IN ('defense', 'both') "
            "OR wall_level IS NOT NULL "
            "OR residence_level IS NOT NULL "
            "OR palace_level IS NOT NULL "
            "OR command_center_level IS NOT NULL) "
        )
        if village_ids is not None:
            ids = sorted({int(v) for v in village_ids})
            if not ids:
                return {}
            placeholders = ",".join("?" for _ in ids)
            sql = (
                "SELECT village_id, COALESCE(reported_at, created_at) AS ts, has_defenders, id "
                "FROM scout_reports "
                f"WHERE server = ? AND village_id IN ({placeholders}) "
                + base_filter
                + "ORDER BY village_id ASC, COALESCE(reported_at, created_at) DESC, id DESC"
            )
            params: tuple = (server, *ids)
        else:
            sql = (
                "SELECT village_id, COALESCE(reported_at, created_at) AS ts, has_defenders, id "
                "FROM scout_reports "
                "WHERE server = ? "
                + base_filter
                + "ORDER BY village_id ASC, COALESCE(reported_at, created_at) DESC, id DESC"
            )
            params = (server,)
        out: dict[int, tuple[float, int | None]] = {}
        with self._connect() as conn:
            for r in conn.execute(sql, params):
                vid = int(r["village_id"])
                if vid in out or r["ts"] is None:
                    continue
                hd = r["has_defenders"]
                out[vid] = (float(r["ts"]), None if hd is None else int(hd))
        return out

    def population_drops_since(
        self,
        server: str,
        defense_scout_times: dict[int, float],
    ) -> dict[int, tuple[int, int, str]]:
        """Return {village_id: (peak_pop, latest_pop, latest_date)} for targets whose population
        dropped in a map snapshot fetched after their latest defense scout.

        Compares the newest snapshot's population against the peak across every snapshot fetched
        after def_ts plus the latest snapshot covering def_ts (fetched_at <= def_ts). If the
        defense scout is newer than the latest snapshot, no drop is reported.
        """
        ids = sorted({int(v) for v, ts in defense_scout_times.items() if ts is not None})
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT vs.village_id, vs.snapshot_date, vs.population, ms.fetched_at
                FROM village_snapshots vs
                JOIN map_snapshots ms
                  ON ms.server = vs.server AND ms.snapshot_date = vs.snapshot_date
                WHERE vs.server = ? AND vs.village_id IN ({placeholders})
                  AND vs.population IS NOT NULL
                ORDER BY vs.village_id ASC, vs.snapshot_date DESC
                """,
                (server, *ids),
            ).fetchall()
        by_vid: dict[int, list[tuple[str, int, float]]] = {}
        for r in rows:
            by_vid.setdefault(int(r["village_id"]), []).append(
                (str(r["snapshot_date"]), int(r["population"]), float(r["fetched_at"]))
            )
        drops: dict[int, tuple[int, int, str]] = {}
        for vid, snaps in by_vid.items():
            def_ts = float(defense_scout_times[vid])
            latest_date, latest_pop, latest_fetched = snaps[0]
            if latest_fetched <= def_ts:
                continue
            relevant_pops: list[int] = []
            for _, pop, fetched in snaps:
                if fetched > def_ts:
                    relevant_pops.append(pop)
                else:
                    relevant_pops.append(pop)
                    break
            if len(relevant_pops) < 2:
                continue
            peak = max(relevant_pops)
            if latest_pop < peak:
                drops[vid] = (peak, latest_pop, latest_date)
        return drops

