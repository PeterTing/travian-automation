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
from travian.v2.koala import KOALA_ADMITTED, KOALA_HELD
from travian.v2.koala_pipeline import KoalaPipelineMixin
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
    koala_held: dict[str, dict[str, Any]] = field(default_factory=dict)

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
            "koala_held": dict(self.koala_held),
        }


class DiscoveryPipeline(KoalaPipelineMixin):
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
        scout_config: tuple[str, str] | None = None,
        report_page: Any = None,
    ) -> None:
        self.gateway = gateway
        self.observation = observation
        self.data_dir = Path(data_dir)
        self.db_path = Path(db_path) if db_path else self.data_dir / "dead_farms.sqlite3"
        self.state_path = Path(state_path) if state_path else self.data_dir / "v2_discovery.json"
        self.server = server
        self.params = params or DiscoveryParams.load()
        self.max_new_per_cycle = max_new_per_cycle
        self.scout_config = scout_config
        self.report_page = report_page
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
        self._koala_reserved: dict[int, dict[str, int]] = {}
        self._koala_now = now

        self._safe(report, "conquered", lambda: self._remove_conquered(villages, slots, latest, report))
        if date and self.state.get("discovered_snapshot") != date:
            self._safe(report, "discover", lambda: self._discover(villages, slots, latest, targets, oasis_meta, now, date, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "recheck", lambda: self._recheck(villages, slots, latest, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "scout", lambda: self._dispatch_scouts(villages, slots, latest, targets, now, report))

        if scout_reports is None:
            self._safe(report, "read_reports", lambda: self._read_live_reports(latest, vid_xy, now, report))
            scout_reports = self._db_scout_reports(vid_xy)
        if raid_reports is None:
            raid_reports = self._db_raid_reports(vid_xy)
        if demolish_reports is None:
            demolish_reports = self._db_demolish_reports(vid_xy)
        slots = self._refresh_slots(slots)
        self._safe(report, "reports", lambda: self._apply_scout_reports(villages, slots, latest, targets, scout_reports, now, report))
        slots = self._refresh_slots(slots)
        _raids_for_koala = list(raid_reports or [])
        self._safe(report, "koala", lambda: self._koala_stage(villages, slots, latest, targets, oasis_meta, _raids_for_koala, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "demolish", lambda: self._demolish(villages, slots, latest, targets, demolish_reports, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "observation", lambda: self._observe(villages, slots, raid_reports, now, report))
        slots = self._refresh_slots(slots)
        self._safe(report, "quarantine", lambda: self._quarantine(villages, slots, latest, targets, oasis_meta, now, report))
        report.koala_held = dict(self.state.get("koala_held") or {})
        self.sync_koala_gateway()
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

    def _scout_source(self, raider: VillageState, tgt: TargetRecord, villages: dict[int, VillageState], min_scouts: int = 2):
        """Follow the v1 scout-village rule (select_scout_village_for_raider).

        Production config pairs every raiding village with 12 (12-S-2C, 19599) and sets
        scout_villages=12, so scouts depart from that dedicated scout village.
        """
        from travian.modules.dead_farm_combat import scout_unit_for_tribe
        from travian.modules.dead_farm_planner import VillageSupply, select_scout_village_for_raider

        cfg = self._scout_config()
        supplies = [
            VillageSupply(
                village_id=int(v.village_id), name=v.name, x=int(v.x), y=int(v.y), tribe=int(v.tribe),
                available_troops={u: int(n or 0) for u, n in (v.home_troops or {}).items()},
            )
            for v in villages.values()
            if int(v.village_id) not in DISABLED_VILLAGES
        ]
        by_id = {sv.village_id: sv for sv in supplies}
        raider_supply = by_id.get(int(raider.village_id))
        if raider_supply is None:
            return None
        chosen = select_scout_village_for_raider(
            raider_supply, int(tgt.x), int(tgt.y), supplies,
            raid_villages=cfg[0], scout_villages=cfg[1], map_radius=self.params.map_radius,
        )
        if chosen is None:
            return None
        sv, unit = chosen
        source = villages.get(int(sv.village_id))
        if source is None:
            return None
        unit = unit or scout_unit_for_tribe(source.tribe) or ""
        if int(source.home_troops.get(unit, 0) or 0) < min_scouts:
            return None
        return source

    def _scout_config(self) -> tuple[str, str]:
        if self.scout_config is not None:
            return self.scout_config
        try:
            from travian.modules.runtime_config import get_param
            from travian.store import load as load_config

            cfg = load_config()
            return (
                str(get_param(cfg, "dead_farm.raid_villages") or ""),
                str(get_param(cfg, "dead_farm.scout_villages") or ""),
            )
        except Exception:
            return ("", "")

    # ---------------------------------------------------------------- scouting
    def _dispatch_scouts(self, villages, slots, latest, targets, now, report: PipelineReport) -> None:
        known = self._targets()
        for xy, info in known.items():
            if info.get("bucket") != PENDING_LIST:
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
            scout_village = self._scout_source(village, tgt, villages)
            if scout_village is None:
                report.errors.append(f"no_scout_village_available:{xy}")
                continue
            sent = self.scouter.dispatch_two_waves(scout_village=scout_village, targets=[tgt], now=now)
            report.scouts_sent += sum(1 for _xy, _m, r in sent if r.ok)
            if any(r.ok for _x, _m, r in sent):
                info["scout_village_id"] = int(scout_village.village_id)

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
                    "defenders": json.loads(r["defenders_json"] or "{}"),
                    "command_center": int(r["command_center_level"] or 0),
                    "both": stype == "both",
                    "resource_total": int(r["total_resources"] or 0) if stype in ("resources", "both") else None,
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

    def _read_live_reports(self, latest, vid_xy, now, report: PipelineReport) -> None:
        """Each cycle, read scout and demolition reports of tracked targets (read-only) into the DB."""
        page = self.report_page
        if page is None or not self.db_path.exists():
            return
        from travian.modules.dead_farm_map import DeadFarmStore
        from travian.v2.report_reader import read_demolition_reports, read_scout_reports

        store = DeadFarmStore(self.db_path)
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
        known = self._targets()
        xy_vid = {xy: vid for vid, xy in vid_xy.items()}
        tracked = {
            int(xy_vid[xy]) for xy, info in known.items()
            if xy in xy_vid and info.get("bucket") in (PENDING_LIST, DEMOLISH_LIST, KOALA_HELD, KOALA_ADMITTED)
        }
        coords = {}
        for xy, info in latest.items():
            x, y = map(int, xy.split("|"))
            coords[(x, y)] = int(info["village_id"])
        res = read_scout_reports(page, store, server, tracked_vids=tracked, coords_to_vid=coords, now=now)
        report.errors.extend(res.get("errors") or [])
        candidates = (
            store.list_catapult_missions(server, status="in_flight", limit=200)
            + store.list_catapult_missions(server, status="awaiting_rescout", limit=200)
        )
        missions = [
            m for m in candidates
            if str(m.get("note") or "").startswith("v2")
            and (m.get("eta_at") is None or now >= float(m["eta_at"]))
        ]
        if missions:
            res = read_demolition_reports(page, store, server, missions, now=now)
            report.errors.extend(res.get("errors") or [])

    def _record_demolition_mission(self, xy, info, village, tgt, plan, now) -> None:
        """Persist the demolition wave: target, source, units, send time and expected arrival."""
        if not self.db_path.exists():
            return
        from travian.modules.dead_farm_map import DeadFarmStore

        store = DeadFarmStore(self.db_path)
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
        x, y = map(int, xy.split("|"))
        dist = _torus(int(village.x), int(village.y), x, y, self.params.map_radius)
        speed = 3.0 if int(plan.catas or 0) > 0 else 4.0  # catapults 3, rams 4 fields/hour
        if dist > 20:
            speed *= 1.0
        eta = now + (dist / speed) * 3600.0 / max(0.1, float(getattr(village, "world_speed", 1.0) or 1.0))
        building = str(plan.target_building or "wall")
        gid = {"wall": 31, "residence": 25, "palace": 26}.get(building, 31)
        level = {"wall": info.get("wall"), "residence": info.get("residence"), "palace": info.get("palace")}.get(building)
        wave = int(info.get("demolish_waves") or 0) + 1
        info["demolish_waves"] = wave
        store.record_catapult_mission(
            server,
            target_village_id=int(info.get("target_village_id") or tgt.village_id or 0),
            source_village_id=int(village.village_id),
            target_x=x, target_y=y,
            building_type=building,
            building_gid=gid,
            initial_level=int(level or 0),
            catapults_sent=int(plan.catas or 0),
            escort_unit="t7",
            escort_count=int(plan.rams or 0),
            sent_at=now,
            eta_at=eta,
            status="in_flight",
            note=f"v2 wave={wave} rams={int(plan.rams or 0)} catapults={int(plan.catas or 0)}",
        )
        info["demolish_eta_at"] = eta

    def _mission_results(self, xy, info) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        x, y = map(int, xy.split("|"))
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            rows = conn.execute(
                "SELECT * FROM catapult_missions WHERE server=? AND target_x=? AND target_y=? AND note LIKE 'v2%' ORDER BY id",
                (server, x, y),
            ).fetchall()
        return [dict(r) for r in rows]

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
            if info is not None and info.get("koala") and info.get("bucket") in (KOALA_HELD, KOALA_ADMITTED):
                if float(rep.get("at") or 0.0) < float(info.get("discovered_at") or 0.0) - 1.0:
                    seen.add(rid)
                    continue
                seen.add(rid)
                self._koala_scout_report(rep, info, villages, slots, latest, targets, now, report)
                continue
            if info is None or info.get("bucket") not in (PENDING_LIST, DEMOLISH_LIST):
                continue
            if float(rep.get("at") or 0.0) < float(info.get("discovered_at") or 0.0) - 1.0:
                seen.add(rid)
                continue
            seen.add(rid)
            if rep.get("scout_died"):
                scout_target = self._target_record(xy, latest.get(xy), targets)
                if is_koala(scout_target):
                    self._record_koala_loss(xy, info, f"scout:{rid}", float(rep.get("at") or now), "scout", {})
            if info.get("bucket") == DEMOLISH_LIST:
                timeout = info.get("demolish_timeout")
                if timeout and rep.get("mode") == "defense":
                    sent = timeout.get("scout_sent_at")
                    if sent is not None and float(rep.get("at") or 0.0) >= float(sent):
                        if rep.get("scout_died"):
                            timeout["scout_sent_at"] = None
                            timeout["retry_at"] = now + 3600.0
                        else:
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
        koala_structures = wall > 0 or residence > 0 or palace > 0 or int(d.get("command_center") or 0) > 0
        if is_koala(tgt) and koala_structures:
            resources = r.get("max_res")
            if resources is None:
                resources = r.get("resource_total")
            self._koala_set_defense(xy, info, d, village, latest, resources=resources)
            self._koala_evaluate(xy, info, villages, slots, latest, targets, now, report)
            return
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
                held = self.state.setdefault("koala_held", {})
                held[xy] = {
                    "village_id": vid,
                    "wall": wall,
                    "residence": residence,
                    "palace": palace,
                    "recorded_at": now,
                    "reason": "koala_wall_or_residence_not_demolished_not_listed",
                }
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

    def _koala_stage(self, villages, slots, latest, targets, oasis_meta, raids, now, report):
        self._koala_adopt_existing(villages, slots, latest, targets, oasis_meta, now)
        self._koala_cycle(villages, slots, latest, targets, raids, now, report)

    # ---------------------------------------------------------------- demolition
    def _set_mission_status(self, mission_id: int, status: str, now: float, result_level: int | None = None) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                "UPDATE catapult_missions SET status=?, result_level=COALESCE(?, result_level), updated_at=? WHERE id=?",
                (status, result_level, now, int(mission_id)),
            )
            conn.commit()

    def _route_demolish_defenders(self, xy, info, village, row, tgt, now) -> None:
        d = info.get("defense") or {}
        self.scouter.apply_report(
            report=ScoutReport(
                xy=xy, mode="defense", has_defenders=True,
                wall=int(d.get("wall") or 0), residence=int(d.get("residence") or 0),
                palace=int(d.get("palace") or 0),
            ),
            target=tgt, village=village, src_list=row.list_name, now=now,
        )
        rec = self.scouter.records.get(xy)
        if rec is not None:
            info["bucket"] = rec.bucket
            info.pop("demolish_scout_defenders", None)

    def _demolish_timeout(self, xy, info, village, villages, tgt, missions, now, report) -> bool:
        '''After ETA + 1 hour without a matching report, confirm with a new defense scout.

        Returns True while confirmation is still outstanding.
        '''
        timeout = info.get("demolish_timeout")
        outstanding = [m for m in missions if str(m.get("status") or "") in ("in_flight", "awaiting_rescout")]
        mission = outstanding[-1] if outstanding else None

        if timeout is None:
            eta = None
            if mission is not None:
                eta = mission.get("eta_at")
            elif not missions and info.get("demolish_sent_at") is not None and not info.get("demolish_result_seen"):
                eta = info.get("demolish_eta_at") or float(info["demolish_sent_at"])
            if eta is None or now <= float(eta) + 3600.0:
                return False
            timeout = {
                "mission_id": int(mission["id"]) if mission is not None else None,
                "eta_at": float(eta),
                "started_at": now,
                "scout_sent_at": None,
                "retry_at": now,
            }
            info["demolish_timeout"] = timeout
            info["post_demolish_scout"] = False
            if mission is not None:
                self._set_mission_status(int(mission["id"]), "awaiting_rescout", now)

        mid = timeout.get("mission_id")
        current = next((m for m in missions if mid is not None and int(m["id"]) == int(mid)), None)
        if current is not None and str(current.get("status")) in ("completed", "failed_defenders"):
            # A late demolition report resolved the mission before the scout returned.
            info.pop("demolish_timeout", None)
            info.pop("post_demolish_scout", None)
            return False

        if info.get("post_demolish_scout") and timeout.get("scout_sent_at") is not None:
            d = info.get("defense") or {}
            wall = int(d.get("wall") or 0)
            residence = int(d.get("residence") or 0)
            palace = int(d.get("palace") or 0)
            if info.get("capital"):
                palace_relevant = 0
            else:
                palace_relevant = palace
            if mid is not None and current is not None:
                levels = {"wall": wall, "residence": residence, "palace": palace}
                b = str(current.get("building_type") or "")
                has_def = bool(d.get("has_defenders"))
                self._set_mission_status(
                    int(mid), "failed_defenders" if has_def else "completed", now,
                    result_level=levels.get(b),
                )
                applied = info.setdefault("applied_missions", [])
                if int(mid) not in applied:
                    applied.append(int(mid))
            info["wall"] = wall
            info["residence"] = residence
            info["palace"] = palace_relevant
            info["demolish_result_seen"] = True
            info["demolish_failed_defenders"] = bool(d.get("has_defenders"))
            if d.get("has_defenders"):
                info["demolish_scout_defenders"] = True
            info.pop("demolish_timeout", None)
            info.pop("post_demolish_scout", None)
            rec = self.scouter.records.get(xy)
            if rec is not None:
                rec.in_flight_def_until = None
            return False

        sent = timeout.get("scout_sent_at")
        if sent is not None and now > float(sent) + 24 * 3600.0:
            timeout["scout_sent_at"] = None
            sent = None
        if sent is None and now >= float(timeout.get("retry_at") or 0):
            if self._send_defense_confirmation(xy, village, villages, tgt, now, report):
                timeout["scout_sent_at"] = now
        report.routed[xy] = "demolish_timeout_rescout"
        return True

    def _demolish(self, villages, slots, latest, targets, reports, now, report: PipelineReport) -> None:
        """Demolition confirmation uses v2's own persisted mission records and their reports.

        No defense re-scout is used, so the 24h re-scout cooldown cannot block confirmation.
        """
        known = self._targets()
        seen = set(self.state.setdefault("seen_demolish_reports", []))
        for rep in reports:
            # Simulation supplies demolition results directly.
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
            if b in ("wall", "residence", "palace"):
                info[b] = lvl
                info["demolish_result_seen"] = True
                info.setdefault("sim_results", []).append({"building": b, "level": lvl})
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
            missions = self._mission_results(xy, info)
            sim_results = info.pop("sim_results", [])
            if sim_results and self.db_path.exists() and missions:
                from travian.modules.dead_farm_map import DeadFarmStore

                store = DeadFarmStore(self.db_path)
                with closing(_ro(self.db_path)) as conn:
                    server = self._server(conn)
                for sr in sim_results:
                    store.complete_catapult_mission(
                        server, target_village_id=int(missions[-1]["target_village_id"]),
                        building_type=sr["building"], result_level=int(sr["level"]), status="completed", now=now,
                    )
                missions = self._mission_results(xy, info)
            timeout_wait = self._demolish_timeout(xy, info, village, villages, tgt, missions, now, report)
            missions = self._mission_results(xy, info)
            if timeout_wait:
                continue
            if info.get("demolish_scout_defenders"):
                report.routed[xy] = "demolish_confirmation_found_defenders"
                self._safe(report, f"demolish defenders {xy}", lambda: self._route_demolish_defenders(
                    xy, info, village, row, tgt, now))
                continue
            pending = False
            for m in missions:
                st = str(m.get("status") or "")
                if st in ("in_flight", "awaiting_rescout"):
                    pending = True
                    continue
                if int(m.get("id") or 0) in set(info.get("applied_missions") or []):
                    continue
                if st == "completed" and m.get("result_level") is not None:
                    b = str(m.get("building_type") or "")
                    if b in ("wall", "residence", "palace"):
                        info[b] = int(m["result_level"])
                    info["demolish_result_seen"] = True
                elif st == "failed_defenders":
                    info["demolish_failed_defenders"] = True
                info.setdefault("applied_missions", []).append(int(m.get("id") or 0))
            wall = int(info.get("wall") or 0)
            residence = int(info.get("residence") or 0)
            palace = int(info.get("palace") or 0)
            if wall == 0 and residence == 0 and palace == 0:
                self._admit_observation(xy, info, village, row, tgt, now, report)
                continue
            if pending:
                continue
            if info.get("demolish_sent_at") is not None and not info.get("demolish_result_seen") and not info.get("demolish_failed_defenders"):
                # Result not read yet. Keep waiting for the mission report; never re-scout for it.
                continue
            info["demolish_result_seen"] = False
            info["demolish_failed_defenders"] = False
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
                self._safe(report, f"record demolish {xy}", lambda: self._record_demolition_mission(xy, info, village, tgt, plan, now))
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
            koala_info = known.get(s.xy) or {}
            if not is_oasis and koala_info.get("koala"):
                self._koala_now = now
                if int(koala_info.get("village_id") or 0) == int(s.village_id):
                    self._record_koala_loss(
                        s.xy, koala_info, f"quarantine:{s.xy}:{now}", now,
                        "red" if s.list_name == RED_LIST else "yellow", {},
                    )
                    self._koala_start_loss(s.xy, koala_info, now)
                    self._koala_park(
                        s.xy, koala_info, village, tgt, slots, report,
                        "koala_loss_waiting_for_defense_scout",
                    )
                    report.quarantine[s.xy] = "koala_loss_waiting_for_defense_scout"
                continue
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
