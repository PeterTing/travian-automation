"""Production dead-farm discovery pipeline for v2.

One path used by the live runner and by the offline simulation:

  daily map.sql snapshots -> detect inactive villages (existing thresholds)
  -> validate -> assign to a raid-enabled village -> inactive row on 待偵查
  -> 1 resource scout + 1 defense scout -> route by reports
  -> 偵查失敗 / 城內有兵力 x4 / 待拆除 (Demolisher) / 觀察效率羊單 (ListOrganizer)
  -> observation raids recorded and persisted -> graduation
  -> the village ListOrganizer places the row in its efficiency band and opens it.

Also: 4-day rechecks, red/yellow sword disposition, conquered-target removal,
ASI exclusion and the KOALA no-demolition rule.

Every game write goes through WriteGateway with the owning role.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from travian.v2.demolisher import Demolisher
from travian.v2.models import SlotRecord, TargetRecord, VillageState
from travian.v2.observation import ObservationTracker
from travian.v2.quarantine import QuarantineHandler
from travian.v2.rules import (
    DISABLED_VILLAGES,
    RECHECK_DAYS,
    attack_floor,
    classify_slot_is_oasis,
    is_asi,
    is_koala,
)
from travian.v2.scouter import DiscoveryScouter, ScoutReport, assign_target_village
from travian.v2.write_gateway import OwnershipViolationError, RuleViolationError, WriteGateway

PENDING_LIST = "待偵查"
FAILED_LIST = "偵查失敗"
DEMOLISH_LIST = "待拆除"
REVIVED_LIST = "死羊復活"
OBSERVATION_LIST = "觀察效率羊單"
DEFENDED_PREFIX = "城內有兵力"
RED_LIST = "v2-red-sword"
YELLOW_LIST = "v2-yellow-sword"
DISCOVERY_MARKERS = (PENDING_LIST, "待偵測", FAILED_LIST, DEFENDED_PREFIX, DEMOLISH_LIST, REVIVED_LIST)
SCOUT_UNITS = {1: "t4", 2: "t4", 3: "t3", 6: "t4", 7: "t3", 8: "t2"}


def is_discovery_list(name: str) -> bool:
    return any(m in (name or "") for m in DISCOVERY_MARKERS)


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _xy(x: Any, y: Any) -> str:
    return f"{int(x)}|{int(y)}"


def _is_natars_row(tribe_id: Any, player_id: Any, player_name: Any = "") -> bool:
    return int(tribe_id or 0) == 5 or int(player_id or 0) == 1 or str(player_name or "").strip().lower() == "natars"


def _torus(ax: int, ay: int, bx: int, by: int, radius: int = 200) -> float:
    size = 2 * radius + 1
    dx = abs(ax - bx)
    dy = abs(ay - by)
    dx = min(dx, size - dx)
    dy = min(dy, size - dy)
    return math.hypot(dx, dy)


@dataclass
class DiscoveryParams:
    inactive_days: int = 3
    max_distance: float = 100.0
    min_population: int = 10
    max_population: int = 0
    map_radius: int = 200
    excluded_alliances: tuple[str, ...] = ()
    raid_villages: tuple[str, ...] = ()

    @classmethod
    def load(cls) -> "DiscoveryParams":
        try:
            from travian.modules.runtime_config import get_param
            from travian.store import load as load_config

            cfg = load_config()
            raid = str(get_param(cfg, "dead_farm.raid_villages") or "")
            excl = str(get_param(cfg, "dead_farm.excluded_alliances") or "")
            return cls(
                inactive_days=int(get_param(cfg, "dead_farm.inactive_days")),
                max_distance=float(get_param(cfg, "dead_farm.max_distance")),
                min_population=int(get_param(cfg, "dead_farm.min_population")),
                max_population=int(get_param(cfg, "dead_farm.max_population")),
                map_radius=int(get_param(cfg, "dead_farm.map_radius")),
                excluded_alliances=tuple(t.strip().upper() for t in excl.replace("，", ",").split(",") if t.strip()),
                raid_villages=tuple(t.strip() for t in raid.replace("，", ",").split(",") if t.strip()),
            )
        except Exception:
            return cls()


@dataclass
class PipelineReport:
    discovered: list[str] = field(default_factory=list)
    assigned: dict[str, int] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    scouts_sent: int = 0
    routed: dict[str, str] = field(default_factory=dict)
    demolished: list[str] = field(default_factory=list)
    admitted_observation: list[str] = field(default_factory=list)
    observation_raids: int = 0
    removed_conquered: list[str] = field(default_factory=list)
    quarantine: dict[str, str] = field(default_factory=dict)
    requeued: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "discovered": list(self.discovered),
            "assigned": dict(self.assigned),
            "rejected": dict(self.rejected),
            "scouts_sent": self.scouts_sent,
            "routed": dict(self.routed),
            "demolished": list(self.demolished),
            "admitted_observation": list(self.admitted_observation),
            "observation_raids": self.observation_raids,
            "removed_conquered": list(self.removed_conquered),
            "quarantine": dict(self.quarantine),
            "requeued": list(self.requeued),
            "errors": list(self.errors),
        }


class DiscoveryPipeline:
    """Coordinates discovery roles. Does not itself bypass WriteGateway."""

    def __init__(
        self,
        *,
        gateway: WriteGateway,
        observation: ObservationTracker,
        data_dir: str | Path = "data",
        server: str = "",
        db_path: str | Path | None = None,
        state_path: str | Path | None = None,
        scout_store_path: str | Path | None = None,
        params: DiscoveryParams | None = None,
        max_new_per_cycle: int = 20,
    ) -> None:
        self.gateway = gateway
        self.observation = observation
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path) if db_path else self.data_dir / "dead_farms.sqlite3"
        self.state_path = Path(state_path) if state_path else self.data_dir / "v2_discovery.json"
        self.server = server
        self.params = params or DiscoveryParams.load()
        self.max_new_per_cycle = max_new_per_cycle
        self.scouter = DiscoveryScouter(
            gateway,
            store_path=Path(scout_store_path) if scout_store_path else self.data_dir / "v2_scout.json",
        )
        self.demolisher = Demolisher(gateway)
        self.quarantine = QuarantineHandler(gateway)
        self.state: dict[str, Any] = self._load_state()

    # ---------------------------------------------------------------- state
    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {}
        base: dict[str, Any] = {}
        return base

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".v2-discovery-", dir=str(self.state_path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)
        self.scouter.save()
        self.observation.save()

    def _targets(self) -> dict[str, dict[str, Any]]:
        return self.state.setdefault("targets", {})

    # ---------------------------------------------------------------- map
    def _server(self, conn: sqlite3.Connection) -> str:
        if self.server:
            from travian.modules.dead_farm_map import normalize_server

            return normalize_server(self.server)
        row = conn.execute("SELECT server FROM map_snapshots ORDER BY id DESC LIMIT 1").fetchone()
        return str(row["server"]) if row else ""

    def latest_map(self) -> tuple[str, dict[str, dict[str, Any]], dict[int, str]]:
        """Latest snapshot date, xy -> village row, and target village_id -> xy."""
        if not self.db_path.exists():
            return "", {}, {}
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            row = conn.execute(
                "SELECT snapshot_date FROM map_snapshots WHERE server=? ORDER BY snapshot_date DESC LIMIT 1",
                (server,),
            ).fetchone()
            if row is None:
                return "", {}, {}
            date = str(row["snapshot_date"])
            by_xy: dict[str, dict[str, Any]] = {}
            by_vid: dict[int, str] = {}
            for r in conn.execute(
                "SELECT * FROM village_snapshots WHERE server=? AND snapshot_date=?", (server, date)
            ):
                d = dict(r)
                key = _xy(d["x"], d["y"])
                by_xy[key] = d
                by_vid[int(d["village_id"])] = key
            return date, by_xy, by_vid

    def _detect(self, villages: dict[int, VillageState]) -> list[Any]:
        from travian.modules.dead_farm_map import DeadFarmStore

        store = DeadFarmStore(self.db_path)
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
        p = self.params
        found: dict[int, Any] = {}
        origins = [(v.x, v.y) for vid, v in villages.items() if vid not in DISABLED_VILLAGES] or [(0, 0)]
        for origin in origins:
            for cand in store.detect_dead_farms(
                server,
                origin=origin,
                inactive_days=p.inactive_days,
                max_distance=p.max_distance,
                min_population=p.min_population,
                max_population=p.max_population,
                excluded_alliance_names=list(p.excluded_alliances),
                exclude_natars=False,
                map_radius=p.map_radius,
            ):
                found.setdefault(int(cand.village_id), cand)
        return list(found.values())

    def inactive_xys(self, villages: dict[int, VillageState]) -> set[str]:
        return {_xy(c.x, c.y) for c in self._detect(villages)}

    # ---------------------------------------------------------------- helpers
    def _raid_villages(self, villages: dict[int, VillageState]) -> dict[int, VillageState]:
        out = {vid: v for vid, v in villages.items() if vid not in DISABLED_VILLAGES}
        tokens = self.params.raid_villages
        if not tokens or any(t in ("全部", "all", "ALL") for t in tokens):
            return out
        picked: dict[int, VillageState] = {}
        for vid, v in out.items():
            for tok in tokens:
                head = tok.split(":")[0].strip()
                if head == str(vid) or (head and v.name.startswith(head)):
                    picked[vid] = v
        return picked or out

    @staticmethod
    def _rows_by_xy(slots: list[SlotRecord]) -> dict[str, list[SlotRecord]]:
        out: dict[str, list[SlotRecord]] = {}
        for s in slots:
            out.setdefault(s.xy, []).append(s)
        return out

    def _find_row(self, slots: list[SlotRecord], xy: str, village_id: int | None = None) -> SlotRecord | None:
        for s in slots:
            if s.xy == xy and (village_id is None or int(s.village_id) == int(village_id)):
                return s
        return None

    def _target_record(self, xy: str, info: dict[str, Any] | None, targets: dict[str, TargetRecord]) -> TargetRecord:
        base = targets.get(xy)
        x, y = map(int, xy.split("|"))
        if info is None:
            if base is not None:
                return base
            return TargetRecord(xy=xy, x=x, y=y)
        natars = _is_natars_row(info.get("tribe_id"), info.get("player_id"), info.get("player_name"))
        return TargetRecord(
            xy=xy, x=x, y=y,
            village_id=int(info.get("village_id") or 0),
            player_id=int(info.get("player_id") or 0) or None,
            is_natars=natars,
            alliance_id=info.get("alliance_id"),
            alliance_name=str(info.get("alliance_name") or ""),
            pop=int(info.get("population") or 0),
            wall=(base.wall if base else None),
            res=(base.res if base else None),
            pal=(base.pal if base else None),
            has_def=(base.has_def if base else None),
            cranny=(base.cranny if base else 0),
        )

    def _default_troops(self, village: VillageState) -> dict[str, int]:
        from travian.v2.list_organizer import _select_default_unit

        unit = _select_default_unit(village)
        return {unit: max(1, attack_floor(village.tribe, unit))}

    def _ensure(self, role: str, village: VillageState, list_name: str) -> bool:
        try:
            res = self.gateway.ensure_list(role, village=village, list_name=list_name, only_losses=True)  # type: ignore[arg-type]
            return bool(res.ok)
        except (OwnershipViolationError, RuleViolationError):
            return False

    def _safe(self, report: PipelineReport, label: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except (OwnershipViolationError, RuleViolationError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
            report.errors.append(f"{label}: {type(exc).__name__}: {exc}")
            return None

    # ---------------------------------------------------------------- run
    def run(
        self,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, Any],
        now: float,
        scout_reports: list[dict[str, Any]] | None = None,
        raid_reports: list[dict[str, Any]] | None = None,
        demolish_reports: list[dict[str, Any]] | None = None,
    ) -> PipelineReport:
        report = PipelineReport()
        date, latest, vid_xy = self.latest_map()
        rows = self._rows_by_xy(slots)

        self._safe(report, "conquered", lambda: self._remove_conquered(villages, slots, latest, report))
        if date and self.state.get("discovered_snapshot") != date:
            self._safe(report, "discover", lambda: self._discover(villages, slots, latest, targets, oasis_meta, now, date, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "recheck", lambda: self._recheck(villages, slots, latest, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "scout", lambda: self._dispatch_scouts(villages, slots, latest, targets, now, report))

        if scout_reports is None:
            scout_reports = self._db_scout_reports(vid_xy)
        if raid_reports is None:
            raid_reports = self._db_raid_reports(vid_xy)
        if demolish_reports is None:
            demolish_reports = self._db_demolish_reports(vid_xy)
        slots = self._refresh_slots(slots)
        self._safe(report, "reports", lambda: self._apply_scout_reports(villages, slots, latest, targets, scout_reports, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "demolish", lambda: self._demolish(villages, slots, latest, targets, demolish_reports, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "observation", lambda: self._observe(villages, slots, raid_reports, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "quarantine", lambda: self._quarantine(villages, slots, latest, targets, oasis_meta, now, report))
        self.save()
        return report

    def _refresh_slots(self, slots):
        fetch = getattr(self.gateway.page, "fetch_live_farm_lists", None)
        if callable(fetch):
            try:
                return fetch(refresh=True)
            except TypeError:
                return fetch()
        return slots

    # ---------------------------------------------------------------- conquered
    def _remove_conquered(self, villages, slots, latest, report: PipelineReport) -> None:
        if not latest:
            return
        known = self._targets()
        for s in slots:
            if s.village_id in DISABLED_VILLAGES or classify_slot_is_oasis(s, {}):
                continue
            if s.is_oasis:
                continue
            info = latest.get(s.xy)
            rec = known.get(s.xy)
            if info is None:
                continue
            if _is_natars_row(info.get("tribe_id"), info.get("player_id"), info.get("player_name")):
                continue
            if rec is None:
                base = self._known_owner(s.xy)
                if base is None:
                    continue
                rec = {"player_id": base}
                known[s.xy] = rec
            if int(info.get("player_id") or 0) == int(rec.get("player_id") or 0):
                continue
            village = villages.get(s.village_id)
            if village is None:
                continue
            role = "DiscoveryScouter" if is_discovery_list(s.list_name) else (
                "QuarantineHandler" if ("sword" in s.list_name or s.list_name == REVIVED_LIST) else "ListOrganizer"
            )
            res = self._safe(report, f"delete {s.xy}", lambda: self.gateway.delete_slot(
                role, village=village, list_name=s.list_name, xy=s.xy, reason="target_conquered"  # type: ignore[arg-type]
            ))
            if res is not None and res.ok:
                report.removed_conquered.append(s.xy)
                rec["bucket"] = "removed_conquered"
                entry = self.observation.entries.get(s.xy)
                if entry is not None:
                    entry.classified = True

    def _known_owner(self, xy: str) -> int | None:
        if not self.db_path.exists():
            return None
        x, y = map(int, xy.split("|"))
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            row = conn.execute(
                "SELECT player_id FROM dead_farm_targets WHERE server=? AND x=? AND y=?",
                (server, x, y),
            ).fetchone()
        return int(row["player_id"]) if row is not None and row["player_id"] is not None else None

    # ---------------------------------------------------------------- discovery
    def _discover(self, villages, slots, latest, targets, oasis_meta, now, date, report: PipelineReport) -> None:
        raid = self._raid_villages(villages)
        own_xy = {_xy(v.x, v.y) for v in villages.values()}
        present = self._rows_by_xy(slots)
        known = self._targets()
        added = 0
        for cand in self._detect(villages):
            xy = _xy(cand.x, cand.y)
            if added >= self.max_new_per_cycle:
                break
            if xy in own_xy or xy in oasis_meta:
                continue
            info = latest.get(xy)
            if info is None:
                report.rejected[xy] = "absent_from_latest_map"
                continue
            if int(cand.alliance_id or 0) == 19 or str(cand.alliance_name or "").strip().upper() == "ASI":
                report.rejected[xy] = "asi"
                continue
            if str(cand.alliance_name or "").strip().upper() in self.params.excluded_alliances:
                report.rejected[xy] = "excluded_alliance"
                continue
            if xy in present:
                continue
            prev = known.get(xy)
            if prev is not None and prev.get("bucket") not in (None, "removed_conquered"):
                continue
            village = assign_target_village(xy, raid, max_distance=self.params.max_distance)
            if village is None:
                report.rejected[xy] = "no_raid_village_within_max_distance"
                continue
            if not self._ensure("DiscoveryScouter", village, PENDING_LIST):
                report.errors.append(f"cannot ensure {PENDING_LIST} in {village.village_id}")
                continue
            tgt = self._target_record(xy, info, targets)
            res = self._safe(report, f"add {xy}", lambda: self.gateway.add_slot(
                "DiscoveryScouter", village=village, list_name=PENDING_LIST, xy=xy,
                troops=self._default_troops(village), active=False, target=tgt, reason="dead_farm_candidate",
            ))
            if res is None or not res.ok:
                continue
            self.scouter.enqueue_candidate(xy)
            known[xy] = {
                "village_id": int(village.village_id),
                "target_village_id": int(cand.village_id),
                "player_id": int(cand.player_id or 0),
                "bucket": PENDING_LIST,
                "discovered_at": now,
                "defense": None,
                "resources": None,
                "demolish_sent_at": None,
            }
            report.discovered.append(xy)
            report.assigned[xy] = int(village.village_id)
            added += 1
        self.state["discovered_snapshot"] = date

    # ---------------------------------------------------------------- recheck
    def _recheck(self, villages, slots, latest, now, report: PipelineReport) -> None:
        known = self._targets()
        inactive = self.inactive_xys(villages) if latest else set()
        for xy, rec in self.scouter.records.items():
            bucket = rec.bucket
            if not (bucket.startswith(DEFENDED_PREFIX) or bucket in (REVIVED_LIST, FAILED_LIST, "山洞大於倉庫")):
                continue
            if rec.recheck_after is None or now < rec.recheck_after:
                continue
            if xy not in inactive:
                rec.recheck_after = now + RECHECK_DAYS * 86400.0
                continue
            info = known.get(xy) or {}
            vid = info.get("village_id")
            row = self._find_row(slots, xy, vid)
            village = villages.get(int(vid)) if vid is not None else None
            if row is None or village is None:
                continue
            if row.list_name != PENDING_LIST:
                if not self._ensure("DiscoveryScouter", village, PENDING_LIST):
                    continue
                mv = self._safe(report, f"recheck {xy}", lambda: self.gateway.atomic_move_slot(
                    "DiscoveryScouter", src_list=row.list_name, dst_list=PENDING_LIST, xy=xy,
                    village=village, require_inactive=True, reason="four_day_recheck",
                ))
                if mv is None or not mv.ok:
                    continue
            rec.bucket = PENDING_LIST
            rec.recheck_after = None
            info["bucket"] = PENDING_LIST
            info["defense"] = None
            info["resources"] = None
            report.requeued.append(xy)
        self.scouter.save()

    # ---------------------------------------------------------------- scouting
    def _dispatch_scouts(self, villages, slots, latest, targets, now, report: PipelineReport) -> None:
        known = self._targets()
        for xy, info in known.items():
            if info.get("bucket") not in (PENDING_LIST, "待拆除_rescout"):
                continue
            vid = int(info.get("village_id") or 0)
            village = villages.get(vid)
            if village is None or vid in DISABLED_VILLAGES:
                continue
            row = self._find_row(slots, xy, vid)
            if row is None:
                continue
            tgt = self._target_record(xy, latest.get(xy), targets)
            if is_asi(tgt):
                continue
            scout_unit = SCOUT_UNITS.get(village.tribe, "t4")
            if int(village.home_troops.get(scout_unit, 0) or 0) < 2 and int(village.total_troops.get(scout_unit, 0) or 0) < 2:
                continue
            sent = self.scouter.dispatch_two_waves(scout_village=village, targets=[tgt], now=now)
            report.scouts_sent += sum(1 for _xy, _m, r in sent if r.ok)
            if info.get("bucket") == "待拆除_rescout" and any(r.ok for _x, _m, r in sent):
                info["bucket"] = DEMOLISH_LIST

    def _db_scout_reports(self, vid_xy: dict[int, str]) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        out: list[dict[str, Any]] = []
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            for r in conn.execute(
                "SELECT * FROM scout_reports WHERE server=? ORDER BY id ASC", (server,)
            ):
                xy = vid_xy.get(int(r["village_id"]))
                if not xy:
                    continue
                stype = str(r["scout_type"] or "")
                mode = "resources" if stype == "resources" else "defense"
                out.append({
                    "id": f"scout:{int(r['id'])}",
                    "xy": xy,
                    "mode": mode,
                    "scout_died": stype == "failed" or int(r["scout_lost"] or 0) > 0,
                    "has_defenders": bool(r["has_defenders"]),
                    "wall": int(r["wall_level"] or 0),
                    "residence": int(r["residence_level"] or 0),
                    "palace": int(r["palace_level"] or 0),
                    "max_res": int(r["total_resources"] or 0) if stype == "resources" else None,
                    "at": float(r["reported_at"] or r["created_at"] or 0.0),
                })
        return out

    def _db_raid_reports(self, vid_xy: dict[int, str]) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        out: list[dict[str, Any]] = []
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            for r in conn.execute("SELECT * FROM raid_history WHERE server=? ORDER BY id ASC", (server,)):
                xy = vid_xy.get(int(r["village_id"]))
                if not xy:
                    continue
                try:
                    sent = json.loads(r["sent_troops_json"] or "{}")
                except ValueError:
                    sent = {}
                out.append({
                    "id": f"raid:{int(r['id'])}",
                    "xy": xy,
                    "haul": float(r["haul_total"] or 0),
                    "carry": float(r["carry_capacity"] or 0),
                    "troops": sum(int(n or 0) for n in sent.values()) or 2,
                    "sword": str(r["sword_color"] or "green"),
                    "at": float(r["raided_at"] or 0.0),
                    "list_name": str(r["farm_list_name"] or ""),
                })
        return out

    def _db_demolish_reports(self, vid_xy: dict[int, str]) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        out: list[dict[str, Any]] = []
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            for r in conn.execute(
                "SELECT * FROM catapult_missions WHERE server=? AND status='completed' ORDER BY id ASC", (server,)
            ):
                xy = vid_xy.get(int(r["target_village_id"])) or _xy(r["target_x"], r["target_y"])
                out.append({
                    "id": f"cata:{int(r['id'])}",
                    "xy": xy,
                    "building": str(r["building_type"] or ""),
                    "result_level": r["result_level"],
                    "at": float(r["updated_at"] or 0.0),
                })
        return out

    # ---------------------------------------------------------------- routing
    def _apply_scout_reports(self, villages, slots, latest, targets, reports, now, report: PipelineReport) -> None:
        known = self._targets()
        seen = set(self.state.setdefault("seen_scout_reports", []))
        for rep in sorted(reports, key=lambda r: float(r.get("at") or 0.0)):
            rid = str(rep.get("id"))
            if rid in seen:
                continue
            xy = str(rep.get("xy") or "")
            info = known.get(xy)
            if info is None or info.get("bucket") not in (PENDING_LIST, DEMOLISH_LIST):
                continue
            if float(rep.get("at") or 0.0) < float(info.get("discovered_at") or 0.0) - 1.0:
                seen.add(rid)
                continue
            seen.add(rid)
            if info.get("bucket") == DEMOLISH_LIST:
                if rep.get("mode") == "defense" and not rep.get("scout_died"):
                    info["defense"] = dict(rep)
                    info["post_demolish_scout"] = True
                continue
            if rep.get("scout_died"):
                self._route_failed(xy, info, villages, slots, latest, targets, now, report)
                continue
            if rep.get("mode") == "defense":
                info["defense"] = dict(rep)
            else:
                info["resources"] = dict(rep)
            if info.get("defense") is not None and info.get("resources") is not None:
                self._route_pair(xy, info, villages, slots, latest, targets, now, report)
        self.state["seen_scout_reports"] = sorted(seen)[-5000:]

    def _current_row(self, slots, xy, vid):
        return self._find_row(slots, xy, vid)

    def _route_failed(self, xy, info, villages, slots, latest, targets, now, report) -> None:
        vid = int(info.get("village_id") or 0)
        village = villages.get(vid)
        row = self._find_row(slots, xy, vid)
        if village is None or row is None:
            return
        self._ensure("DiscoveryScouter", village, FAILED_LIST)
        tgt = self._target_record(xy, latest.get(xy), targets)
        self.scouter.apply_report(
            report=ScoutReport(xy=xy, mode="defense", scout_died=True),
            target=tgt, village=village, src_list=row.list_name, now=now,
        )
        info["bucket"] = FAILED_LIST
        report.routed[xy] = FAILED_LIST

    def _route_pair(self, xy, info, villages, slots, latest, targets, now, report) -> None:
        vid = int(info.get("village_id") or 0)
        village = villages.get(vid)
        row = self._find_row(slots, xy, vid)
        if village is None or row is None:
            return
        d = info["defense"]
        r = info["resources"]
        tgt = self._target_record(xy, latest.get(xy), targets)
        has_def = bool(d.get("has_defenders"))
        wall = int(d.get("wall") or 0)
        residence = int(d.get("residence") or 0)
        palace = int(d.get("palace") or 0)
        capital = bool(latest.get(xy, {}).get("is_capital"))
        max_res = r.get("max_res")
        cranny = int(tgt.cranny or 0)
        if has_def:
            bucket = self.scouter.apply_report(
                report=ScoutReport(xy=xy, mode="defense", has_defenders=True, wall=wall, residence=residence, palace=palace),
                target=tgt, village=village, src_list=row.list_name, now=now,
            )
            info["bucket"] = bucket
            report.routed[xy] = bucket
            return
        if max_res is not None and cranny > 0 and int(max_res) <= cranny:
            rec = self.scouter.records.get(xy)
            if rec is not None:
                rec.bucket = "山洞大於倉庫"
                rec.recheck_after = now + RECHECK_DAYS * 86400.0
            info["bucket"] = "山洞大於倉庫"
            report.routed[xy] = "山洞大於倉庫"
            return
        structures = wall > 0 or residence > 0 or (palace > 0 and not capital)
        if structures:
            if is_koala(tgt):
                rec = self.scouter.records.get(xy)
                if rec is not None:
                    rec.bucket = "KOALA不拆"
                    rec.recheck_after = now + RECHECK_DAYS * 86400.0
                info["bucket"] = "KOALA不拆"
                report.routed[xy] = "KOALA不拆"
                return
            self._ensure("DiscoveryScouter", village, DEMOLISH_LIST)
            if row.list_name != DEMOLISH_LIST:
                mv = self._safe(report, f"to demolish {xy}", lambda: self.gateway.atomic_move_slot(
                    "DiscoveryScouter", src_list=row.list_name, dst_list=DEMOLISH_LIST, xy=xy,
                    village=village, target=tgt, require_inactive=True, reason="scout_needs_demolition",
                ))
                if mv is None or not mv.ok:
                    return
            rec = self.scouter.records.get(xy)
            if rec is not None:
                rec.bucket = DEMOLISH_LIST
            info["bucket"] = DEMOLISH_LIST
            info["wall"] = wall
            info["residence"] = residence
            info["palace"] = 0 if capital else palace
            info["capital"] = capital
            report.routed[xy] = DEMOLISH_LIST
            return
        self._admit_observation(xy, info, village, row, tgt, now, report)

    def _admit_observation(self, xy, info, village, row, tgt, now, report) -> None:
        if not self._ensure("ListOrganizer", village, OBSERVATION_LIST):
            report.errors.append(f"cannot ensure {OBSERVATION_LIST} in {village.village_id}")
            return
        if row.list_name != OBSERVATION_LIST:
            mv = self._safe(report, f"to observation {xy}", lambda: self.gateway.atomic_move_slot(
                "ListOrganizer", src_list=row.list_name, dst_list=OBSERVATION_LIST, xy=xy,
                village=village, target=tgt, require_inactive=True, reason="scout_clean_to_observation",
            ))
            if mv is None or not mv.ok:
                return
        troops = self._default_troops(village)
        self._safe(report, f"observation troops {xy}", lambda: self.gateway.edit_slot_troops(
            "ListOrganizer", list_name=OBSERVATION_LIST, xy=xy, troops=troops, village=village, target=tgt,
            reason="observation_initial_troops",
        ))
        act = self._safe(report, f"observation open {xy}", lambda: self.gateway.set_slot_active(
            "ListOrganizer", list_name=OBSERVATION_LIST, xy=xy, active=True, village=village, target=tgt,
            reason="observation_open",
        ))
        self.observation.admit_dead_farm(xy=xy, village_id=int(village.village_id), now=now, initial_troops=sum(troops.values()))
        rec = self.scouter.records.get(xy)
        if rec is not None:
            rec.bucket = OBSERVATION_LIST
        info["bucket"] = OBSERVATION_LIST
        info["observation_active"] = bool(act is not None and act.ok)
        report.admitted_observation.append(xy)
        report.routed[xy] = OBSERVATION_LIST

    # ---------------------------------------------------------------- demolition
    def _demolish(self, villages, slots, latest, targets, reports, now, report: PipelineReport) -> None:
        known = self._targets()
        seen = set(self.state.setdefault("seen_demolish_reports", []))
        for rep in reports:
            rid = str(rep.get("id"))
            xy = str(rep.get("xy") or "")
            info = known.get(xy)
            if rid in seen or info is None or info.get("bucket") != DEMOLISH_LIST:
                continue
            seen.add(rid)
            if rep.get("result_level") is None:
                continue
            lvl = int(rep.get("result_level") or 0)
            b = str(rep.get("building") or "")
            if b == "wall":
                info["wall"] = lvl
            elif b == "residence":
                info["residence"] = lvl
            elif b == "palace":
                info["palace"] = lvl
        self.state["seen_demolish_reports"] = sorted(seen)[-2000:]

        for xy, info in known.items():
            if info.get("bucket") != DEMOLISH_LIST:
                continue
            vid = int(info.get("village_id") or 0)
            village = villages.get(vid)
            row = self._find_row(slots, xy, vid)
            if village is None or row is None:
                continue
            tgt = self._target_record(xy, latest.get(xy), targets)
            wall = int(info.get("wall") or 0)
            residence = int(info.get("residence") or 0)
            palace = int(info.get("palace") or 0)
            if info.get("post_demolish_scout") and info.get("defense"):
                d = info["defense"]
                wall, residence, palace = int(d.get("wall") or 0), int(d.get("residence") or 0), int(d.get("palace") or 0)
                if d.get("has_defenders"):
                    info["bucket"] = PENDING_LIST
                    continue
            if wall == 0 and residence == 0 and palace == 0:
                self._admit_observation(xy, info, village, row, tgt, now, report)
                continue
            sent_at = info.get("demolish_sent_at")
            if sent_at is not None and not info.get("post_demolish_scout"):
                # Wait for the demolition result; if none is recorded within 6h, rescout defenses.
                if now - float(sent_at) >= 6 * 3600.0:
                    info["bucket"] = "待拆除_rescout"
                continue
            if sent_at is not None and info.get("post_demolish_scout"):
                info["post_demolish_scout"] = False
            tgt.wall, tgt.res, tgt.pal, tgt.has_def = wall, residence, palace, 0
            plan = self._safe(report, f"demolish {xy}", lambda: self.demolisher.plan_and_dispatch(
                source_village=village, target=tgt, is_capital_palace=bool(info.get("capital")),
            ))
            if plan is None:
                continue
            if plan.action == "ready_for_observation":
                self._admit_observation(xy, info, village, row, tgt, now, report)
            elif plan.action == "send_demolish" and plan.write_result is not None and plan.write_result.ok:
                info["demolish_sent_at"] = now
                info["post_demolish_scout"] = False
                report.demolished.append(xy)
            elif plan.action.startswith("skip"):
                report.routed[xy] = plan.action

    # ---------------------------------------------------------------- observation
    def _observe(self, villages, slots, raids, now, report: PipelineReport) -> None:
        seen = set(self.state.setdefault("seen_raid_reports", []))
        obs_rows = {(s.village_id, s.xy): s for s in slots if "觀察效率" in s.list_name}
        for raid in sorted(raids, key=lambda r: float(r.get("at") or 0.0)):
            rid = str(raid.get("id"))
            if rid in seen:
                continue
            xy = str(raid.get("xy") or "")
            entry = self.observation.entries.get(xy)
            if entry is None or entry.classified:
                continue
            if float(raid.get("at") or 0.0) < float(entry.entered_at):
                seen.add(rid)
                continue
            seen.add(rid)
            if str(raid.get("sword") or "green") != "green":
                continue
            suggested = self.observation.record_raid(
                xy=xy, haul=float(raid.get("haul") or 0.0), carry_cap=float(raid.get("carry") or 0.0),
                troop_count=int(raid.get("troops") or entry.last_troop_count or 2),
            )
            report.observation_raids += 1
            row = obs_rows.get((entry.village_id, xy))
            village = villages.get(entry.village_id)
            if row is None or village is None:
                continue
            current = {u: int(n) for u, n in row.troops.items() if int(n or 0) > 0}
            if len(current) != 1:
                continue
            unit = next(iter(current))
            want = max(attack_floor(village.tribe, unit), int(suggested))
            cap = int(village.home_troops.get(unit, 0) or 0) or int(village.total_troops.get(unit, 0) or 0)
            if cap > 0:
                want = min(want, max(cap, current[unit]))
            if want != current[unit]:
                self._safe(report, f"observation resize {xy}", lambda: self.gateway.edit_slot_troops(
                    "ListOrganizer", list_name=row.list_name, xy=xy, troops={unit: want}, village=village,
                    reason="observation_dynamic_troops",
                ))
        self.state["seen_raid_reports"] = sorted(seen)[-20000:]

    # ---------------------------------------------------------------- quarantine
    def _quarantine(self, villages, slots, latest, targets, oasis_meta, now, report: PipelineReport) -> None:
        from travian.v2.models import PlannedRow

        known = self._targets()
        by_player: dict[int, list[tuple[str, str]]] = {}
        for s in slots:
            t = targets.get(s.xy)
            if t is not None and t.player_id and not s.is_oasis:
                by_player.setdefault(int(t.player_id), []).append((s.list_name, s.xy))
        for s in list(slots):
            if s.village_id in DISABLED_VILLAGES:
                continue
            if s.list_name not in (RED_LIST, YELLOW_LIST):
                continue
            village = villages.get(s.village_id)
            if village is None:
                continue
            info_map = latest.get(s.xy) or {}
            tgt = self._target_record(s.xy, info_map or None, targets)
            is_oasis = bool(s.is_oasis) or s.xy in oasis_meta
            row = PlannedRow(
                village_id=s.village_id, xy=s.xy, x=s.x, y=s.y, dx=0, dy=0, distance=s.distance,
                is_oasis=is_oasis, oasis_kind=None, is_natars=bool(tgt.is_natars), player_id=tgt.player_id,
                troops=dict(s.troops), orig_troops=dict(s.troops), rt_hours=1.0, waves=1,
                expected_cycle_res=0.0, effective_cycle_res=0.0, efficiency=0.0, active=False,
            )
            if is_oasis:
                # Oasis swords are returned by ListOrganizer; a stray oasis row goes back closed.
                report.quarantine[s.xy] = "oasis_left_to_list_organizer"
                continue
            decision = self._safe(report, f"quarantine {s.xy}", lambda: self.quarantine.process_quarantine_row(
                row=row, src_list=s.list_name, targets={**targets, s.xy: tgt},
                all_active_slots_by_player=by_player,
            ))
            if decision is None:
                continue
            report.quarantine[s.xy] = decision.disposition
            if decision.disposition == "player_revived":
                for moved in [s.xy, *decision.moved_extra_xys]:
                    rec = self.scouter.records.get(moved)
                    if rec is None:
                        rec = self.scouter.enqueue_candidate(moved)
                    rec.bucket = REVIVED_LIST
                    rec.recheck_after = now + RECHECK_DAYS * 86400.0
                    known.setdefault(moved, {"village_id": s.village_id, "player_id": tgt.player_id, "discovered_at": now})
                    known[moved]["bucket"] = REVIVED_LIST
                    entry = self.observation.entries.get(moved)
                    if entry is not None:
                        entry.classified = True
            elif decision.disposition == "natars_rescout_demolish":
                self._ensure("DiscoveryScouter", village, PENDING_LIST)
                mv = self._safe(report, f"natars rescout {s.xy}", lambda: self.gateway.atomic_move_slot(
                    "DiscoveryScouter", src_list=s.list_name, dst_list=PENDING_LIST, xy=s.xy,
                    village=village, target=tgt, require_inactive=True, reason="natars_sword_rescout",
                ))
                if mv is not None and mv.ok:
                    self.scouter.enqueue_candidate(s.xy)
                    known[s.xy] = {
                        "village_id": int(s.village_id),
                        "player_id": int(info_map.get("player_id") or 1),
                        "bucket": PENDING_LIST,
                        "discovered_at": now,
                        "defense": None,
                        "resources": None,
                        "demolish_sent_at": None,
                    }

    # ---------------------------------------------------------------- organizer hooks
    def observation_pins(self) -> set[str]:
        return {xy for xy, e in self.observation.entries.items() if not e.classified}

    def graduated_xys(self) -> set[str]:
        return {xy for xy, e in self.observation.entries.items() if e.classified}
