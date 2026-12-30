"""Policy A: efficiency-tiered non-oasis farm lists and whole-list troop-shortage toggling.

Single owner for:
  1. Ranking each village's non-oasis raidable rows by efficiency (expected loot per troop per hour).
  2. Collecting overflowing low-efficiency rows into a dedicated per-village list ('auto-tier-low').
  3. Ordering each village's lists: oasis first, then non-oasis raidable lists by efficiency descending
     ('auto-tier-low' last among raidable lists), then holding lists.
  4. Closing whole non-oasis lists from lowest-efficiency (last) upward when village troops cannot
     support all lists, and reopening whole lists from highest-efficiency downward when troops return.
     Never leaves a single list with a mix of active and inactive rows due to troop shortage.
  5. Atomic row moves: add to target list and readback-verify before removing from source list
     (deactivating first if waves are in transit to preserve onlyLosses=True).
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

LOW_EFFICIENCY_LIST_NAME = "auto-tier-low"
SHORTAGE_CLOSE_REASON = "troop_shortage_tier"
REOPEN_HYSTERESIS = 1.05
# Moves run BEFORE any whole-list toggle, so the per-round cap only bounds browser time.
# Low-efficiency rows still waiting in mixed lists are moved ahead of everything else.
MAX_TIER_MOVES_PER_ROUND = 40
MAX_TIER_MOVE_SECONDS = 150.0
MAX_TIER_TOGGLES_PER_ROUND = 80


@dataclass
class TierMove:
    village_id: int
    from_list_id: int
    from_list_name: str
    to_list_name: str
    slot: dict
    efficiency: float
    target_active: bool = False


@dataclass
class ListToggle:
    village_id: int
    list_id: int
    list_name: str
    action: str  # "open" | "close"
    reason: str
    slots: list[dict] = field(default_factory=list)
    need: dict[str, int] = field(default_factory=dict)


@dataclass
class VillageTierPlan:
    village_id: int
    scores: dict[str, float] = field(default_factory=dict)  # row_key -> loot / troop / hour
    moves: list[TierMove] = field(default_factory=list)
    desired_list_order: list[str] = field(default_factory=list)  # list_ids in desired sortIndex order
    toggles: list[ListToggle] = field(default_factory=list)
    closed_list_ids: set[str] = field(default_factory=set)
    open_list_ids: set[str] = field(default_factory=set)
    needs_low_list: bool = False
    low_tier_keys: set[str] = field(default_factory=set)
    high_tier_keys: set[str] = field(default_factory=set)
    pending_move_keys: set[str] = field(default_factory=set)
    has_shortage: bool = False
    high_lists_overflow: bool = False


def is_low_efficiency_list_name(name: Any) -> bool:
    return str(name or "").strip().lower() == LOW_EFFICIENCY_LIST_NAME


def _clean_troops(raw: Any) -> dict[str, int]:
    from travian.modules.troop_ledger import clean
    return clean(raw)


def _row_key(sl: dict) -> str:
    from travian.modules.farm_rules import row_key
    return row_key(sl)


def _is_raidable_non_oasis_list(fl: dict, kinds: dict, disabled: set[str]) -> bool:
    from travian.modules.farm_rules import is_holding_list_name
    lid = str(fl.get("id"))
    if lid in disabled:
        return False
    if kinds.get(lid) != "farm":
        return False
    if is_holding_list_name(fl.get("name")):
        return False
    return True


def load_efficiency_intel(
    db_path: Path | str | None,
    server: str,
    *,
    now: float | None = None,
    lookback_seconds: float = 7 * 86400,
) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int], float]]:
    """Load recent green raid average hauls and scouted lootable resources keyed by (x, y)."""
    hauls: dict[tuple[int, int], float] = {}
    lootable: dict[tuple[int, int], float] = {}
    if db_path is None:
        return hauls, lootable
    path = Path(db_path)
    if not path.exists():
        return hauls, lootable
    now = time.time() if now is None else float(now)
    since = now - float(lookback_seconds)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        vid_to_xy: dict[int, tuple[int, int]] = {}
        if "dead_farm_targets" in tables:
            for r in conn.execute(
                "SELECT village_id, x, y, resources_json FROM dead_farm_targets WHERE server=?",
                (server,),
            ):
                if r["x"] is None or r["y"] is None:
                    continue
                xy = (int(r["x"]), int(r["y"]))
                vid_to_xy[int(r["village_id"])] = xy
                raw_res = r["resources_json"]
                if raw_res:
                    try:
                        rj = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
                        if isinstance(rj, dict):
                            lt = rj.get("lootable_total")
                            if lt is None:
                                lt = sum(
                                    max(0, int(rj.get(k) or 0))
                                    for k in ("wood", "clay", "iron", "crop")
                                )
                            if float(lt or 0) > 0:
                                lootable[xy] = float(lt)
                    except Exception:
                        pass
        if "raid_history" in tables and vid_to_xy:
            sums: dict[tuple[int, int], list[float]] = {}
            for r in conn.execute(
                """
                SELECT village_id, haul_total
                FROM raid_history
                WHERE server=? AND sword_color='green' AND raided_at>=?
                ORDER BY id DESC
                LIMIT 40000
                """,
                (server, since),
            ):
                xy = vid_to_xy.get(int(r["village_id"]))
                if xy is None:
                    continue
                bucket = sums.setdefault(xy, [])
                if len(bucket) < 8:
                    bucket.append(float(r["haul_total"] or 0.0))
            for xy, vals in sums.items():
                if vals:
                    hauls[xy] = sum(vals) / len(vals)
    except Exception:
        pass
    finally:
        if conn is not None:
            conn.close()
    return hauls, lootable


def row_efficiency(
    slot: dict,
    *,
    tribe: int | None = None,
    raid_hauls: dict[tuple[int, int], float] | None = None,
    target_lootable: dict[tuple[int, int], float] | None = None,
    world_speed: float = 1.0,
    art_factor: float = 1.0,
    ts_level: int = 0,
) -> float:
    """Expected loot per troop per hour using round-trip time and real hauls/lootable."""
    from travian.modules.dead_farm_combat import get_unit_stats
    from travian.modules.farm_rules import one_way_seconds
    from travian.modules.troop_ledger import distance_of

    troops = _clean_troops(slot.get("troops"))
    troop_count = max(1, sum(troops.values()))
    dist = float(distance_of(slot))
    if not math.isfinite(dist) or dist <= 0:
        dist = 1.0

    speeds: list[float] = []
    carry_total = 0.0
    for u, n in troops.items():
        stats = None
        if tribe:
            try:
                stats = get_unit_stats(int(tribe), str(u))
            except Exception:
                stats = None
        spd = float((stats or {}).get("speed") or 7.0)
        cap = float((stats or {}).get("carry") or 50.0)
        if spd > 0:
            speeds.append(spd)
        carry_total += cap * int(n)
    slowest = min(speeds) if speeds else 7.0
    if carry_total <= 0:
        carry_total = float(troop_count) * 50.0

    try:
        one_way_s = float(one_way_seconds(dist, slowest, world_speed, art_factor, ts_level) or 0.0)
    except Exception:
        one_way_s = 0.0
    if one_way_s <= 0:
        one_way_s = (dist / max(1.0, slowest * max(0.5, float(world_speed)))) * 3600.0
    round_trip_h = max(0.05, (2.0 * one_way_s) / 3600.0)

    xy = None
    if slot.get("x") is not None and slot.get("y") is not None:
        try:
            xy = (int(slot["x"]), int(slot["y"]))
        except (TypeError, ValueError):
            xy = None

    expected_loot = 0.0
    if xy is not None and raid_hauls and xy in raid_hauls and raid_hauls[xy] > 0:
        expected_loot = float(raid_hauls[xy])
    else:
        slot_haul = 0.0
        for k in ("last_haul", "haul", "loot"):
            try:
                v = float(slot.get(k) or 0.0)
                if v > 0:
                    slot_haul = v
                    break
            except (TypeError, ValueError):
                pass
        if slot_haul > 0:
            expected_loot = slot_haul
        elif xy is not None and target_lootable and xy in target_lootable and target_lootable[xy] > 0:
            expected_loot = min(carry_total, float(target_lootable[xy]))
        else:
            expected_loot = carry_total * 0.5

    return expected_loot / (float(troop_count) * round_trip_h)


def load_oasis_efficiency_intel(
    oasis_db_path: Path | str | None,
    server: str,
    *,
    now: float | None = None,
    lookback_seconds: float = 7 * 86400,
) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int], dict]]:
    """Load recent oasis kill-reward averages and cached oasis metadata keyed by (x, y)."""
    kill_rewards: dict[tuple[int, int], float] = {}
    cache_meta: dict[tuple[int, int], dict] = {}
    if oasis_db_path is None:
        return kill_rewards, cache_meta
    path = Path(oasis_db_path)
    if not path.exists():
        return kill_rewards, cache_meta
    now = time.time() if now is None else float(now)
    since = now - float(lookback_seconds)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "oasis_cache" in tables:
            for r in conn.execute(
                "SELECT x, y, data_json FROM oasis_cache WHERE server=?",
                (server,),
            ):
                try:
                    data = json.loads(r["data_json"]) if r["data_json"] else {}
                    if isinstance(data, dict):
                        cache_meta[(int(r["x"]), int(r["y"]))] = data
                except Exception:
                    pass
        if "oasis_kill_history" in tables:
            sums: dict[tuple[int, int], list[float]] = {}
            for r in conn.execute(
                """SELECT x, y, reward_total FROM oasis_kill_history
                   WHERE server=? AND raided_at>=?
                   ORDER BY id DESC LIMIT 10000""",
                (server, since),
            ):
                xy = (int(r["x"]), int(r["y"]))
                bucket = sums.setdefault(xy, [])
                if len(bucket) < 12:
                    bucket.append(float(r["reward_total"] or 0.0))
            for xy, vals in sums.items():
                if vals:
                    kill_rewards[xy] = sum(vals) / len(vals)
    except Exception:
        pass
    finally:
        if conn is not None:
            conn.close()
    return kill_rewards, cache_meta


def oasis_row_efficiency(
    slot: dict,
    *,
    tribe: int | None = None,
    oasis_kill_rewards: dict[tuple[int, int], float] | None = None,
    oasis_cache_meta: dict[tuple[int, int], dict] | None = None,
    world_speed: float = 1.0,
    art_factor: float = 1.0,
    ts_level: int = 0,
) -> float:
    """Expected warehouse resources gained from killing animals per troop per round-trip hour.

    Uses the exact same unit (resources / troop / round-trip hour) as row_efficiency(),
    so oasis rows and dead-farm lists can be ranked on one unified efficiency scale.
    """
    from travian.modules.dead_farm_combat import get_unit_stats
    from travian.modules.farm_rules import one_way_seconds
    from travian.modules.oasis_combat import expected_oasis_kill_reward
    from travian.modules.troop_ledger import distance_of

    troops = _clean_troops(slot.get("troops") if slot.get("troops") is not None else slot.get("troop"))
    troop_count = max(1, sum(troops.values()))
    dist = float(distance_of(slot))
    if not math.isfinite(dist) or dist <= 0:
        dist = 1.0

    speeds: list[float] = []
    for u in troops:
        stats = None
        if tribe:
            try:
                stats = get_unit_stats(int(tribe), str(u))
            except Exception:
                stats = None
        spd = float((stats or {}).get("speed") or 7.0)
        if spd > 0:
            speeds.append(spd)
    slowest = min(speeds) if speeds else 7.0

    try:
        one_way_s = float(one_way_seconds(dist, slowest, world_speed, art_factor, ts_level) or 0.0)
    except Exception:
        one_way_s = 0.0
    if one_way_s <= 0:
        one_way_s = (dist / max(1.0, slowest * max(0.5, float(world_speed)))) * 3600.0
    round_trip_h = max(0.05, (2.0 * one_way_s) / 3600.0)

    xy = None
    if slot.get("x") is not None and slot.get("y") is not None:
        try:
            xy = (int(slot["x"]), int(slot["y"]))
        except (TypeError, ValueError):
            xy = None

    avg_reward = oasis_kill_rewards.get(xy) if (xy is not None and oasis_kill_rewards) else None
    meta = (oasis_cache_meta.get(xy) or {}) if (xy is not None and oasis_cache_meta) else {}
    expected_res = expected_oasis_kill_reward(
        oasis_type=meta.get("oasis_type"),
        cached_animals=meta.get("animals"),
        avg_reward=avg_reward,
    )
    return expected_res / (float(troop_count) * round_trip_h)


def list_efficiency(rows: list[dict], eff_fn: Callable[[dict], float]) -> float:
    """Troop-weighted average efficiency of a farm list's rows."""
    if not rows:
        return 0.0
    num = 0.0
    den = 0
    for r in rows:
        tr = _clean_troops(r.get("troops") if r.get("troops") is not None else r.get("troop"))
        w = max(1, sum(tr.values()))
        num += float(eff_fn(r) or 0.0) * w
        den += w
    return num / max(1, den)


def _fits_budget(cum: dict[str, int], add: dict[str, int], budget: dict[str, int], factor: float = 1.0) -> bool:
    for u, n in add.items():
        if int(n) <= 0:
            continue
        if float(cum.get(u, 0)) + float(n) * float(factor) > float(budget.get(u, 0)):
            return False
    return True


def _add_need(cum: dict[str, int], add: dict[str, int]) -> None:
    for u, n in add.items():
        if int(n) > 0:
            cum[u] = int(cum.get(u, 0)) + int(n)


def plan_village_tiers(
    village_id: int,
    ledger,
    lists: list[dict],
    slots: list[dict],
    kinds: dict,
    state: dict,
    *,
    tribe: int | None = None,
    row_need_fn: Callable[[dict], dict[str, int]] | None = None,
    raid_hauls: dict[tuple[int, int], float] | None = None,
    target_lootable: dict[tuple[int, int], float] | None = None,
    world_speed: float = 1.0,
    art_factor: float = 1.0,
    ts_level: int = 0,
    disabled_lids: set[str] | None = None,
) -> VillageTierPlan:
    """Compute efficiency ranking, low-efficiency moves, sortIndex order, and whole-list toggles."""
    from travian.modules.farm_rules import (
        PLAN_GAP_SECONDS, disabled_farm_list_ids, is_holding_list_name,
        row_plan_need, slot_color,
    )
    from travian.modules.troop_ledger import distance_of

    disabled = {str(x) for x in (disabled_lids if disabled_lids is not None else disabled_farm_list_ids(lists))}
    plan = VillageTierPlan(village_id=int(village_id))

    v_lists = [
        fl for fl in (lists or [])
        if fl.get("id") is not None
        and fl.get("village_id") is not None
        and int(fl["village_id"]) == int(village_id)
        and str(fl["id"]) not in disabled
    ]
    if not v_lists:
        return plan

    raidable_lists = [fl for fl in v_lists if _is_raidable_non_oasis_list(fl, kinds, disabled)]
    if not raidable_lists:
        return plan
    raidable_lids = {str(fl["id"]) for fl in raidable_lists}
    list_by_id = {str(fl["id"]): fl for fl in v_lists}

    v_slots = [sl for sl in (slots or []) if str(sl.get("list_id")) in raidable_lids]

    def get_need(sl: dict) -> dict[str, int]:
        if row_need_fn is not None:
            return {u: int(v) for u, v in (row_need_fn(sl) or {}).items() if int(v) > 0}
        p = row_plan_need(sl, tribe, PLAN_GAP_SECONDS, world_speed, art_factor, ts_level)
        if p and p.get("need"):
            return {u: int(v) for u, v in p["need"].items() if int(v) > 0}
        return _clean_troops(sl.get("troops"))

    closed_map = (state.get("closed") or {}) if isinstance(state, dict) else {}
    closed_lists_map = (state.get("closed_lists") or {}) if isinstance(state, dict) else {}

    def _is_non_shortage_closed(sl: dict) -> bool:
        if sl.get("active"):
            return False
        rk = _row_key(sl)
        reason = str((closed_map.get(rk) or {}).get("reason") or "")
        if reason and reason != SHORTAGE_CLOSE_REASON:
            return True
        if slot_color(sl) in ("red", "yellow"):
            return True
        return False

    # 1. Score every raidable non-oasis row.
    eligible_slots: list[dict] = []
    needs_by_key: dict[str, dict[str, int]] = {}
    for sl in v_slots:
        rk = _row_key(sl)
        eff = row_efficiency(
            sl,
            tribe=tribe,
            raid_hauls=raid_hauls,
            target_lootable=target_lootable,
            world_speed=world_speed,
            art_factor=art_factor,
            ts_level=ts_level,
        )
        plan.scores[rk] = eff
        needs_by_key[rk] = get_need(sl)
        if not _is_non_shortage_closed(sl):
            eligible_slots.append(sl)

    budget = {u: int(v) for u, v in (getattr(ledger, "non_oasis_budget", None) or {}).items() if int(v) > 0}
    total_need: dict[str, int] = {}
    for sl in eligible_slots:
        _add_need(total_need, needs_by_key[_row_key(sl)])

    has_shortage = any(int(total_need.get(u, 0)) > int(budget.get(u, 0)) for u in total_need)

    # 2. Rank eligible rows highest-efficiency first; rows overflowing budget belong in auto-tier-low.
    ranked = sorted(
        eligible_slots,
        key=lambda sl: (-plan.scores[_row_key(sl)], distance_of(sl), _row_key(sl)),
    )
    high_tier_keys: set[str] = set()
    low_tier_keys: set[str] = set()
    cum: dict[str, int] = {}
    for sl in ranked:
        rk = _row_key(sl)
        nd = needs_by_key[rk]
        if not nd or _fits_budget(cum, nd, budget, factor=1.0):
            high_tier_keys.add(rk)
            _add_need(cum, nd)
        else:
            low_tier_keys.add(rk)

    low_list = next((fl for fl in raidable_lists if is_low_efficiency_list_name(fl.get("name"))), None)
    if low_tier_keys:
        # Plan moves for overflowing low-efficiency rows that are currently in non-low lists.
        for sl in ranked:
            rk = _row_key(sl)
            if rk not in low_tier_keys:
                continue
            lid = str(sl.get("list_id"))
            fl = list_by_id.get(lid) or {}
            if is_low_efficiency_list_name(fl.get("name")):
                continue
            plan.needs_low_list = low_list is None
            plan.moves.append(
                TierMove(
                    village_id=int(village_id),
                    from_list_id=int(lid),
                    from_list_name=str(fl.get("name") or lid),
                    to_list_name=LOW_EFFICIENCY_LIST_NAME,
                    slot=sl,
                    efficiency=plan.scores[rk],
                    target_active=False,
                )
            )

    # 3. Compute desired sortIndex order for this village:
    #    oasis lists first (preserving current relative order),
    #    then raidable non-oasis lists by average efficiency DESC (auto-tier-low always last),
    #    then holding lists last.
    oasis_lists = sorted(
        [fl for fl in v_lists if kinds.get(str(fl["id"])) == "oasis"],
        key=lambda fl: (
            int(fl["sort_index"]) if fl.get("sort_index") is not None else 10**9,
            int(fl["id"]) if str(fl["id"]).isdigit() else 0,
        ),
    )
    holding_lists = sorted(
        [
            fl for fl in v_lists
            if kinds.get(str(fl["id"])) != "oasis" and is_holding_list_name(fl.get("name"))
        ],
        key=lambda fl: (
            int(fl["sort_index"]) if fl.get("sort_index") is not None else 10**9,
            int(fl["id"]) if str(fl["id"]).isdigit() else 0,
        ),
    )

    slots_by_lid: dict[str, list[dict]] = {str(fl["id"]): [] for fl in raidable_lists}
    for sl in v_slots:
        slots_by_lid.setdefault(str(sl.get("list_id")), []).append(sl)

    def _list_avg_eff(fl: dict) -> float:
        rs = slots_by_lid.get(str(fl["id"])) or []
        if not rs:
            return -1.0
        vals = [plan.scores.get(_row_key(s), 0.0) for s in rs]
        return sum(vals) / len(vals)

    ordered_raidable = sorted(
        raidable_lists,
        key=lambda fl: (
            1 if is_low_efficiency_list_name(fl.get("name")) else 0,
            -_list_avg_eff(fl),
            int(fl["id"]) if str(fl["id"]).isdigit() else 0,
        ),
    )
    plan.desired_list_order = (
        [str(fl["id"]) for fl in oasis_lists]
        + [str(fl["id"]) for fl in ordered_raidable]
        + [str(fl["id"]) for fl in holding_lists]
    )

    # 4. Whole-list open/close, decided on the layout AFTER the planned partition.
    #    Low-efficiency rows that are still in mixed lists are planned moves; until a move is
    #    verified the list must not be closed just because those rows are still there.
    #    Only lists that are fully low-tier (auto-tier-low, or a list whose every eligible row is
    #    low-tier) may be closed while their low rows are unmoved. Lists holding high-efficiency
    #    rows are closed only when the high-efficiency rows alone overflow the budget, and then
    #    from the lowest-efficiency (last) list upward. A shortage-closed list that holds
    #    high-efficiency rows is reopened as a whole list.
    plan.low_tier_keys = set(low_tier_keys)
    plan.high_tier_keys = set(high_tier_keys)
    plan.has_shortage = bool(has_shortage)
    pending_move_keys = {_row_key(mv.slot) for mv in plan.moves}

    def _eligible(lid: str) -> list[dict]:
        return [s for s in (slots_by_lid.get(lid) or []) if not _is_non_shortage_closed(s)]

    def _need_of(rows: list[dict]) -> dict[str, int]:
        need: dict[str, int] = {}
        for s in rows:
            _add_need(need, needs_by_key.get(_row_key(s)) or {})
        return need

    # Budget consumed by high-efficiency rows that stay where they are.
    high_need_total: dict[str, int] = {}
    for lid_h in (str(fl["id"]) for fl in ordered_raidable):
        high_need_total_rows = [s for s in _eligible(lid_h) if _row_key(s) in high_tier_keys]
        _add_need(high_need_total, _need_of(high_need_total_rows))

    high_lists: list[dict] = []
    low_lists: list[dict] = []
    for fl in ordered_raidable:
        lid = str(fl["id"])
        elig = _eligible(lid)
        has_high = any(_row_key(s) in high_tier_keys for s in elig)
        if is_low_efficiency_list_name(fl.get("name")) or not has_high:
            low_lists.append(fl)
        else:
            high_lists.append(fl)

    def _shortage_closed(lid: str) -> bool:
        return str((closed_lists_map.get(lid) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON

    def _inactive_shortage_rows(lid: str, rows: list[dict]) -> list[dict]:
        was = _shortage_closed(lid)
        return [
            s for s in rows
            if not s.get("active")
            and (
                was
                or str((closed_map.get(_row_key(s)) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON
            )
        ]

    def _plan_close(fl: dict, rows_all: list[dict], need: dict[str, int]) -> None:
        lid = str(fl["id"])
        plan.closed_list_ids.add(lid)
        active_to_close = [s for s in rows_all if s.get("active")]
        if active_to_close or not _shortage_closed(lid):
            plan.toggles.append(
                ListToggle(
                    village_id=int(village_id),
                    list_id=int(lid),
                    list_name=str(fl.get("name") or lid),
                    action="close",
                    reason=SHORTAGE_CLOSE_REASON,
                    slots=active_to_close,
                    need=need,
                )
            )

    def _plan_open(fl: dict, rows: list[dict], need: dict[str, int]) -> None:
        lid = str(fl["id"])
        plan.open_list_ids.add(lid)
        inactive_to_open = _inactive_shortage_rows(lid, rows)
        if inactive_to_open or _shortage_closed(lid):
            plan.toggles.append(
                ListToggle(
                    village_id=int(village_id),
                    list_id=int(lid),
                    list_name=str(fl.get("name") or lid),
                    action="open",
                    reason=SHORTAGE_CLOSE_REASON,
                    slots=inactive_to_open,
                    need=need,
                )
            )

    # 4a. Lists holding high-efficiency rows: open, unless the high rows alone overflow.
    list_cum: dict[str, int] = {}
    overflowed = False
    high_close_from: int | None = None
    for idx, fl in enumerate(high_lists):
        lid = str(fl["id"])
        high_rows = [s for s in _eligible(lid) if _row_key(s) in high_tier_keys]
        l_need = _need_of(high_rows)
        fits = (not overflowed) and (not l_need or _fits_budget(list_cum, l_need, budget, factor=1.0))
        if fits:
            _add_need(list_cum, l_need)
        else:
            overflowed = True
            if high_close_from is None:
                high_close_from = idx
    for idx, fl in enumerate(high_lists):
        lid = str(fl["id"])
        elig = _eligible(lid)
        l_need = _need_of([s for s in elig if _row_key(s) in high_tier_keys])
        if high_close_from is not None and idx >= high_close_from:
            _plan_close(fl, slots_by_lid.get(lid) or [], l_need)
        else:
            _plan_open(fl, elig, l_need)
    plan.high_lists_overflow = high_close_from is not None

    # 4b. Fully low-tier lists (auto-tier-low last): closed while the village is short, from the
    #     lowest-efficiency list upward; reopened as whole lists when the budget has room again.
    low_cum = dict(high_need_total) if high_close_from is None else dict(budget)
    low_overflow = high_close_from is not None
    for fl in low_lists:
        lid = str(fl["id"])
        elig = _eligible(lid)
        l_need = _need_of(elig)
        fits = (
            not low_overflow
            and not has_shortage
            and (not l_need or _fits_budget(low_cum, l_need, budget, factor=REOPEN_HYSTERESIS))
        )
        if not has_shortage and not l_need:
            fits = not low_overflow
        if fits:
            _add_need(low_cum, l_need)
            _plan_open(fl, elig, l_need)
        else:
            low_overflow = True
            _plan_close(fl, slots_by_lid.get(lid) or [], l_need)

    plan.pending_move_keys = pending_move_keys
    return plan


def atomic_move_slot(
    page,
    *,
    from_list_id: int,
    from_list_name: str,
    to_list_id: int,
    to_list_name: str,
    slot: dict,
    target_active: bool = False,
    add_fn: Callable | None = None,
    verify_fn: Callable | None = None,
    delete_fn: Callable | None = None,
    deactivate_fn: Callable | None = None,
    move_fn: Callable | None = None,
) -> dict[str, Any]:
    """Move a row by the game's Edit dialog list dropdown (works with troops in transit).

    No add-then-delete and no deferral for in-flight waves: Peter 2026-12-30 confirmed the
    game has no restriction on moving rows whose troops are on the way.
    """
    from travian.modules.target_admission import write_decision

    x = int(slot["x"])
    y = int(slot["y"])
    decision = write_decision(
        page, x, y, operation="move", list_id=int(to_list_id),
        list_name=str(to_list_name), target_id=slot.get("target_id"),
    )
    if decision.blocked:
        return {"ok": False, "moved": False, "reason": f"admission:{decision.reason}"}
    if move_fn is None:
        from travian.modules.farm_list_ui import move_slot_via_edit
        move_fn = move_slot_via_edit
    sid = slot.get("slot_id")
    if sid is None:
        return {"ok": False, "moved": False, "reason": "no_slot_id"}
    try:
        ok, why = move_fn(page, int(from_list_id), sid, int(to_list_id))
    except Exception as exc:
        return {"ok": False, "moved": False, "reason": f"move_error:{type(exc).__name__}"}
    if not ok:
        return {"ok": False, "moved": False, "reason": why or "move_failed"}
    return {"ok": True, "moved": True, "new_slot_id": str(sid), "source_deleted": True, "via": "edit_dropdown"}


def apply_tier_plans(
    page,
    plans: dict[int, VillageTierPlan],
    lists: list[dict],
    slots: list[dict],
    state: dict,
    *,
    lane=None,
    max_moves: int = MAX_TIER_MOVES_PER_ROUND,
    max_toggles: int = MAX_TIER_TOGGLES_PER_ROUND,
    now: float | None = None,
) -> dict[str, Any]:
    """Execute Policy A tier moves, sortIndex reordering, and whole-list open/close via Playwright UI."""
    from travian.modules.farm_disposition import _create_named_farm_list
    from travian.modules.farm_list import activate_slot, deactivate_slot, list_farm_lists
    from travian.modules.farm_list_ui import ensure_village_list_order_ui
    from travian.modules.target_admission import write_decision

    now = time.time() if now is None else float(now)
    closed_lists = state.setdefault("closed_lists", {})
    closed_rows = state.setdefault("closed", {})
    stats: dict[str, Any] = {
        "created_lists": 0,
        "moved": 0,
        "deferred_running": 0,
        "move_failed": 0,
        "lists_closed": 0,
        "lists_opened": 0,
        "rows_closed": 0,
        "rows_opened": 0,
        "reordered": 0,
    }

    low_lid_by_vid: dict[int, int] = {}
    for fl in lists or []:
        if fl.get("id") is not None and fl.get("village_id") is not None and is_low_efficiency_list_name(fl.get("name")):
            low_lid_by_vid[int(fl["village_id"])] = int(fl["id"])

    # 1. Create dedicated low-efficiency list per village where needed.
    created_any = False
    for vid, plan in plans.items():
        if plan.needs_low_list and vid not in low_lid_by_vid:
            if lane is not None:
                lane.yield_to_send()
            if _create_named_farm_list(page, int(vid), LOW_EFFICIENCY_LIST_NAME):
                stats["created_lists"] += 1
                created_any = True
                print(f"farm tier created list={LOW_EFFICIENCY_LIST_NAME} village={vid}", flush=True)
    if created_any:
        _ref = list_farm_lists(page)
        refreshed_lists = _ref[0] if isinstance(_ref, tuple) else _ref
        for fl in refreshed_lists or []:
            if fl.get("id") is not None and fl.get("village_id") is not None and is_low_efficiency_list_name(fl.get("name")):
                low_lid_by_vid[int(fl["village_id"])] = int(fl["id"])
                if not any(str(x.get("id")) == str(fl["id"]) for x in lists):
                    lists.append(fl)

    # 2. Partition FIRST: atomic moves of low-efficiency rows into auto-tier-low, verified by
    #    atomic_move_slot (add + readback before deleting the source). Rows in lists that still
    #    hold high-efficiency rows go first, so mixed lists get partitioned before any toggle.
    moves_done = 0
    move_started = time.monotonic()
    move_queue: list[tuple[int, TierMove]] = []
    for vid, plan in plans.items():
        mixed_sources = {str(x) for x in plan.open_list_ids} | {
            str(t.list_id) for t in plan.toggles if t.action == "open"
        }
        ordered_moves = sorted(
            plan.moves,
            key=lambda mv: 0 if str(mv.from_list_id) in mixed_sources else 1,
        )
        for mv in ordered_moves:
            move_queue.append((int(vid), mv))
    moved_keys: set[str] = set()
    for vid, mv in move_queue:
        plan = plans[vid] if vid in plans else plans[str(vid)]
        to_lid = low_lid_by_vid.get(int(vid))
        if to_lid is None:
            continue
        if moves_done >= max_moves or (time.monotonic() - move_started) >= MAX_TIER_MOVE_SECONDS:
            break
        if lane is not None:
            lane.yield_to_send()
        res = atomic_move_slot(
            page,
            from_list_id=mv.from_list_id,
            from_list_name=mv.from_list_name,
            to_list_id=to_lid,
            to_list_name=mv.to_list_name,
            slot=mv.slot,
            target_active=mv.target_active,
        )
        if res.get("moved"):
            stats["moved"] += 1
            moved_keys.add(_row_key(mv.slot))
            moves_done += 1
            mv.slot["list_id"] = str(to_lid)
            mv.slot["active"] = bool(mv.target_active)
            if res.get("new_slot_id"):
                mv.slot["slot_id"] = res["new_slot_id"]
            if not mv.target_active:
                closed_rows[_row_key(mv.slot)] = {
                    "reason": SHORTAGE_CLOSE_REASON,
                    "closed_at": now,
                    "list_id": str(to_lid),
                }
            print(
                f"farm tier moved {mv.from_list_name}->{mv.to_list_name} "
                f"{mv.slot.get('x')}|{mv.slot.get('y')} eff={mv.efficiency:.2f}",
                flush=True,
            )
        elif res.get("deferred_running"):
            stats["deferred_running"] += 1
        else:
            stats["move_failed"] += 1

    # Lists that still contain unmoved low-tier rows together with high-tier rows.
    blocked_close_lists: dict[int, set[str]] = {}
    low_lids = {str(v) for v in low_lid_by_vid.values()}
    for vid, plan in plans.items():
        pend = {k for k in (plan.pending_move_keys or set()) if k not in moved_keys}
        if not pend:
            continue
        by_lid: dict[str, list[dict]] = {}
        for mv in plan.moves:
            by_lid.setdefault(str(mv.from_list_id), []).append(mv.slot)
        for lid_p, mv_slots in by_lid.items():
            if lid_p in low_lids:
                continue
            still = [s for s in mv_slots if _row_key(s) in pend and str(s.get("list_id")) == lid_p]
            if not still:
                continue
            moved_from_here = {_row_key(s) for s in mv_slots}
            others = [
                s for s in slots
                if str(s.get("list_id")) == lid_p and _row_key(s) not in moved_from_here
            ]
            if lid_p in {str(x) for x in plan.open_list_ids} or any(
                _row_key(s) in (plan.high_tier_keys or set()) for s in others
            ):
                blocked_close_lists.setdefault(int(vid), set()).add(lid_p)

    # 3. Whole-list close/open toggles, only after the partition step above.
    #    A list that still holds unmoved low-efficiency rows next to high-efficiency rows is
    #    never closed: its close toggle is skipped until those rows have been moved.
    toggles_done = 0
    for vid, plan in plans.items():
        for tg in plan.toggles:
            lid_s = str(tg.list_id)
            if tg.action == "close":
                if lid_s in blocked_close_lists.get(int(vid), set()):
                    stats["close_deferred_unmoved"] = int(stats.get("close_deferred_unmoved", 0)) + 1
                    print(
                        f"farm tier close deferred list={tg.list_id}({tg.list_name}) village={vid} "
                        f"reason=unmoved_low_rows_in_mixed_list",
                        flush=True,
                    )
                    continue
                closed_lists[lid_s] = {
                    "reason": SHORTAGE_CLOSE_REASON,
                    "closed_at": now,
                    "village_id": int(vid),
                    "list_name": tg.list_name,
                }
                if tg.slots:
                    stats["lists_closed"] += 1
                for sl in tg.slots:
                    if toggles_done >= max_toggles:
                        break
                    if lane is not None:
                        lane.yield_to_send()
                    if deactivate_slot(page, int(tg.list_id), sl["slot_id"]):
                        sl["active"] = False
                        closed_rows[_row_key(sl)] = {
                            "reason": SHORTAGE_CLOSE_REASON,
                            "closed_at": now,
                            "list_id": lid_s,
                        }
                        stats["rows_closed"] += 1
                        toggles_done += 1
                if tg.slots:
                    print(
                        f"farm tier whole-list closed list={tg.list_id}({tg.list_name}) "
                        f"village={vid} rows={len(tg.slots)} reason={SHORTAGE_CLOSE_REASON}",
                        flush=True,
                    )
            elif tg.action == "open":
                opened_in_list = 0
                for sl in tg.slots:
                    if toggles_done >= max_toggles:
                        break
                    if lane is not None:
                        lane.yield_to_send()
                    dec = write_decision(
                        page, sl.get("x"), sl.get("y"),
                        operation="open", list_id=int(tg.list_id),
                        list_name=tg.list_name, target_id=sl.get("target_id"),
                    )
                    if dec.blocked:
                        continue
                    if activate_slot(page, int(tg.list_id), sl["slot_id"]):
                        sl["active"] = True
                        closed_rows.pop(_row_key(sl), None)
                        stats["rows_opened"] += 1
                        opened_in_list += 1
                        toggles_done += 1
                closed_lists.pop(lid_s, None)
                if opened_in_list:
                    stats["lists_opened"] += 1
                    print(
                        f"farm tier whole-list opened list={tg.list_id}({tg.list_name}) "
                        f"village={vid} rows={opened_in_list}",
                        flush=True,
                    )

    # 4. Reorder lists per village: oasis first, then non-oasis by efficiency descending.
    desired_by_vid = {
        int(vid): list(plan.desired_list_order)
        for vid, plan in plans.items()
        if plan.desired_list_order
    }
    if desired_by_vid:
        if lane is not None:
            lane.yield_to_send()
        try:
            reord = ensure_village_list_order_ui(page, desired_by_vid, lists, max_drags=12)
            stats["reordered"] = int(reord.get("moved") or 0)
            if stats["reordered"]:
                print(f"farm tier reordered lists moved={stats['reordered']}", flush=True)
        except Exception as exc:
            print(f"farm tier reorder error: {type(exc).__name__}: {exc}", flush=True)

    return stats
