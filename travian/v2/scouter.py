"""Step 5 DiscoveryScouter: single owner of map.sql discovery, 2-wave scouting, and 4-day recheck.

Fixes the v1 hourly duplicate defense scout root cause (160|-73 at 08:33, 09:50, 10:57, 12:00):
  - In v1, next_scout_after was overloaded for both in-flight deadline and 24h cooldown, and 6+
    callers wiped next_scout_after=None when requeuing STATE_SCOUT_DEF_QUEUED.
  - In v2, ScoutRecord separates:
      * in_flight_def_until / in_flight_res_until (persisted on dispatch, NEVER wiped by requeues)
      * last_def_scout_at / last_res_scout_at (monotonic 24h rescout_cooldown, NEVER wiped)
      * recheck_after (4-day cooldown for 城內有兵力 and 死羊復活; re-enters 待偵測 ONLY if
        map.sql confirms the player is inactive again).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from travian.v2.models import TargetRecord, VillageState
import math
from travian.v2.rules import DISABLED_VILLAGES, RECHECK_DAYS, is_asi, is_koala, unit_stat
from travian.v2.write_gateway import WriteGateway, WriteResult

SCOUT_INFLIGHT_HOURS = 12.0
DEFAULT_RESCOUT_COOLDOWN_HOURS = 24.0
SENTINEL_CHIEF_TROOPS = {"t9": 22}


@dataclass
class ScoutRecord:
    xy: str
    bucket: str = "待偵測"
    in_flight_def_until: float | None = None
    in_flight_res_until: float | None = None
    last_def_scout_at: float | None = None
    last_res_scout_at: float | None = None
    recheck_after: float | None = None
    dispatch_count_def: int = 0
    dispatch_count_res: int = 0


@dataclass
class ScoutReport:
    xy: str
    mode: Literal["defense", "resources"]
    scout_died: bool = False
    has_defenders: bool = False
    wall: int = 0
    residence: int = 0
    palace: int = 0
    is_capital_palace: bool = False
    max_res: int = 0
    cranny: int = 0


def assign_target_village(
    target_xy: str,
    villages: dict[int, VillageState],
    *,
    max_distance: float = 100.0,
) -> VillageState | None:
    """Assign a dead-farm candidate to the best raid-enabled village strictly within max_distance.

    Scores by travel time weighted by available raid-troop surplus so fast/surplus villages
    handle candidates quicker without ever relaxing max_distance.
    """
    try:
        tx, ty = map(int, target_xy.split("|"))
    except ValueError:
        return None
    best_v: VillageState | None = None
    best_score = float("inf")
    for vid, v in villages.items():
        if vid in DISABLED_VILLAGES:
            continue
        dx = abs(tx - v.x); dx = min(dx, 401 - dx)
        dy = abs(ty - v.y); dy = min(dy, 401 - dy)
        dist = math.hypot(dx, dy)
        if dist > max_distance:
            continue
        scout_u = {1: "t4", 2: "t4", 3: "t3", 6: "t4", 7: "t3", 8: "t2"}.get(v.tribe, "t4")
        scout_speed = max(1.0, unit_stat(v.tribe, scout_u)[2] * float(v.artifact_factor or 1.0))
        surplus = sum(int(n or 0) for u, n in v.total_troops.items() if u in ("t1", "t2", "t3", "t4", "t5", "t6"))
        surplus_factor = 0.6 + 0.4 * min(3.0, surplus / 15000.0)
        score = dist / (scout_speed * surplus_factor)
        if score < best_score:
            best_score = score
            best_v = v
    return best_v


def classify_defended_bucket(wall: int, residence: int, palace: int) -> str:
    has_wall = wall > 0
    has_rp = (residence + palace) > 0
    if not has_wall and not has_rp:
        return "城內有兵力、無城牆無行宮"
    if has_wall and not has_rp:
        return "城內有兵力、有城牆無行宮"
    if not has_wall and has_rp:
        return "城內有兵力、無城牆有行宮"
    return "城內有兵力、有城牆有行宮"


class DiscoveryScouter:
    """Single owner of Step 5 scouting, persistent in_flight/cooldowns, and 4-day rechecks."""

    def __init__(
        self,
        gateway: WriteGateway,
        *,
        store_path: str | Path | None = None,
        rescout_cooldown_hours: float = DEFAULT_RESCOUT_COOLDOWN_HOURS,
        recheck_days: float = RECHECK_DAYS,
        inflight_hours: float = SCOUT_INFLIGHT_HOURS,
        max_scouts_per_cycle: int = 10,
    ) -> None:
        self.gateway = gateway
        self.store_path = Path(store_path) if store_path else None
        self.rescout_cooldown_s = rescout_cooldown_hours * 3600.0
        self.recheck_s = recheck_days * 86400.0
        self.inflight_s = inflight_hours * 3600.0
        self.max_scouts_per_cycle = max_scouts_per_cycle
        self.records: dict[str, ScoutRecord] = {}
        if self.store_path and self.store_path.exists():
            self._load()

    def _load(self) -> None:
        if not self.store_path or not self.store_path.exists():
            return
        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        for xy, d in raw.items():
            self.records[xy] = ScoutRecord(**d)

    def save(self) -> None:
        if not self.store_path:
            return
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(
            json.dumps({k: asdict(v) for k, v in self.records.items()}, indent=2),
            encoding="utf-8",
        )

    def enqueue_candidate(self, xy: str) -> ScoutRecord:
        """Enqueue a map.sql candidate into 待偵測 WITHOUT EVER wiping in_flight or last_scout_at!"""
        rec = self.records.get(xy)
        if rec is None:
            rec = ScoutRecord(xy=xy, bucket="待偵測")
            self.records[xy] = rec
        else:
            rec.bucket = "待偵測"
            # CRITICAL v2 invariant: NEVER wipe in_flight_* or last_*_scout_at on requeue!
        self.save()
        return rec

    def can_dispatch(self, xy: str, mode: Literal["defense", "resources"], now: float) -> tuple[bool, str]:
        rec = self.records.get(xy)
        if rec is None:
            return True, "ok"
        if mode == "defense":
            if rec.in_flight_def_until is not None and now < rec.in_flight_def_until:
                return False, "in_flight_def"
            if rec.last_def_scout_at is not None and (now - rec.last_def_scout_at) < self.rescout_cooldown_s:
                return False, "rescout_cooldown_24h"
        else:
            if rec.in_flight_res_until is not None and now < rec.in_flight_res_until:
                return False, "in_flight_res"
            if rec.last_res_scout_at is not None and (now - rec.last_res_scout_at) < self.rescout_cooldown_s:
                return False, "rescout_cooldown_24h"
        return True, "ok"

    def dispatch_two_waves(
        self,
        *,
        scout_village: VillageState,
        targets: list[TargetRecord],
        now: float,
    ) -> list[tuple[str, str, WriteResult]]:
        """Dispatch 1 resource + 1 defense scout per eligible target, throttled by scout capacity."""
        dispatched: list[tuple[str, str, WriteResult]] = []
        from travian.modules.dead_farm_combat import scout_unit_for_tribe

        scout_unit = scout_unit_for_tribe(scout_village.tribe) or "t4"
        avail_scouts = int(scout_village.home_troops.get(scout_unit, 0) or 0)
        budget = min(self.max_scouts_per_cycle, avail_scouts // 2)

        for tgt in targets:
            if budget <= 0:
                break
            if is_asi(tgt):
                continue
            rec = self.records.get(tgt.xy) or self.enqueue_candidate(tgt.xy)

            sent_any = False
            for mode in ("resources", "defense"):
                ok_to_send, _why = self.can_dispatch(tgt.xy, mode, now)  # type: ignore[arg-type]
                if not ok_to_send:
                    continue
                dist = max(1.0, ((tgt.x - scout_village.x) ** 2 + (tgt.y - scout_village.y) ** 2) ** 0.5)
                eta_epoch = now + (dist / 16.0) * 3600.0
                res = self.gateway.send_scout(
                    "DiscoveryScouter",
                    source_village=scout_village,
                    target=tgt,
                    mode=mode,  # type: ignore[arg-type]
                    eta_epoch=eta_epoch,
                )
                dispatched.append((tgt.xy, mode, res))
                if res.ok:
                    sent_any = True
                    if mode == "defense":
                        rec.in_flight_def_until = now + self.inflight_s
                        rec.last_def_scout_at = now
                        rec.dispatch_count_def += 1
                    else:
                        rec.in_flight_res_until = now + self.inflight_s
                        rec.last_res_scout_at = now
                        rec.dispatch_count_res += 1
            if sent_any:
                budget -= 1
                self.save()
        return dispatched

    def dispatch_batch_two_waves(
        self,
        *,
        source_village: VillageState,
        targets: list[TargetRecord],
        now: float,
        max_parallel: int = 6,
    ) -> list[tuple[str, str, WriteResult]]:
        """Prioritize candidates by pop/distance and dispatch parallel 2-wave 1-scout pairs."""
        def _priority(t: TargetRecord) -> float:
            dx = abs(t.x - source_village.x); dx = min(dx, 401 - dx)
            dy = abs(t.y - source_village.y); dy = min(dy, 401 - dy)
            dist = max(5.0, math.hypot(dx, dy))
            return -(float(t.pop or 10) / dist)

        ordered = sorted(targets, key=_priority)[: max(1, int(max_parallel))]
        return self.dispatch_two_waves(scout_village=source_village, targets=ordered, now=now)

    def apply_report(
        self,
        *,
        report: ScoutReport,
        target: TargetRecord,
        village: VillageState,
        src_list: str,
        now: float,
    ) -> str:
        """Process a scout report and route target to its next lifecycle bucket."""
        rec = self.records.get(report.xy) or ScoutRecord(xy=report.xy)
        self.records[report.xy] = rec
        if report.mode == "defense":
            rec.in_flight_def_until = None
            rec.last_def_scout_at = now
        else:
            rec.in_flight_res_until = None
            rec.last_res_scout_at = now

        # 1. Scout died -> 偵查失敗 (inactive)
        if report.scout_died:
            rec.bucket = "偵查失敗"
            rec.recheck_after = now + self.recheck_s
            self.gateway.atomic_move_slot(
                "DiscoveryScouter", src_list=src_list, dst_list="偵查失敗", xy=report.xy, require_inactive=True
            )
            self.save()
            return "偵查失敗"

        # 2. Has defenders -> 4 城內有兵力 buckets (inactive + t9=22 sentinel) + 4-day recheck
        if report.has_defenders:
            dst = classify_defended_bucket(report.wall, report.residence, report.palace)
            rec.bucket = dst
            rec.recheck_after = now + self.recheck_s
            mv = self.gateway.atomic_move_slot(
                "DiscoveryScouter", src_list=src_list, dst_list=dst, xy=report.xy, require_inactive=True
            )
            if mv.ok:
                self.gateway.edit_slot_troops(
                    "DiscoveryScouter",
                    list_name=dst,
                    xy=report.xy,
                    troops=dict(SENTINEL_CHIEF_TROOPS),
                    village=village,
                    target=target,
                    allow_sentinel_chief=True,
                )
            self.save()
            return dst

        # 3. 0 defenders, cranny >= max_res -> unprofitable (do NOT enter 觀察效率羊單)
        if report.mode == "resources" and report.max_res <= report.cranny:
            rec.bucket = "山洞大於倉庫"
            rec.recheck_after = now + self.recheck_s
            self.save()
            return "山洞大於倉庫"

        # 4. 0 defenders + wall/residence/palace -> Demolisher (unless KOALA or capital palace)
        has_struct = report.wall > 0 or report.residence > 0 or (report.palace > 0 and not report.is_capital_palace)
        if has_struct and not is_koala(target):
            rec.bucket = "待拆除"
            self.save()
            return "待拆除"

        # 5. Clean 0 defenders, no wall/residence -> hand to ListOrganizer -> 觀察效率羊單
        rec.bucket = "觀察效率羊單"
        self.save()
        return "觀察效率羊單"

    def evaluate_4day_rechecks(
        self,
        *,
        inactive_xys_from_map: set[str],
        now: float,
    ) -> list[str]:
        """Peter Decision #3: after 4 days, return 城內有兵力 / 死羊復活 targets to 待偵測 ONLY if inactive again."""
        requeued: list[str] = []
        for xy, rec in self.records.items():
            if not (rec.bucket.startswith("城內有兵力") or rec.bucket == "死羊復活"):
                continue
            if rec.recheck_after is None or now < rec.recheck_after:
                continue
            if xy not in inactive_xys_from_map:
                # Still active on map.sql -> do NOT rescout; push recheck window forward
                continue
            rec.bucket = "待偵測"
            rec.recheck_after = None
            requeued.append(xy)
        if requeued:
            self.save()
        return requeued

    def cleanup_unexpected_active_rows(self, holding_lists: dict[str, list[dict]]) -> list[WriteResult]:
        """Same-cycle cleanup right after Start all if any row in DiscoveryScouter lists is active."""
        results: list[WriteResult] = []
        for lname, rows in holding_lists.items():
            for sl in rows:
                if sl.get("active"):
                    results.append(
                        self.gateway.set_slot_active(
                            "DiscoveryScouter", list_name=lname, xy=sl["xy"], active=False
                        )
                    )
        return results
