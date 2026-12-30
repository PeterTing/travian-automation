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
MAX_TIER_MOVES_PER_ROUND = 8
MAX_TIER_MOVE_SECONDS = 90.0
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

    # 4. Whole-list open/close from highest efficiency to lowest efficiency.
    #    Close whole lists starting from the lowest-efficiency (last) list when troops can't support all.
    #    Never mix active and inactive rows inside a list due to troop shortage.
    list_cum: dict[str, int] = {}
    overflowed = False
    for idx, fl in enumerate(ordered_raidable):
        lid = str(fl["id"])
        lname = str(fl.get("name") or lid)
        l_slots = [s for s in (slots_by_lid.get(lid) or []) if not _is_non_shortage_closed(s)]
        l_need: dict[str, int] = {}
        for s in l_slots:
            _add_need(l_need, needs_by_key.get(_row_key(s)) or {})

        was_shortage_closed = (
            str((closed_lists_map.get(lid) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON
        )
        factor = REOPEN_HYSTERESIS if was_shortage_closed else 1.0

        # If this is auto-tier-low and village is still in shortage, keep it whole-list closed.
        if is_low_efficiency_list_name(lname) and has_shortage and not _fits_budget(list_cum, l_need, budget, factor=factor):
            overflowed = True

        fits = (not overflowed) and (not l_need or _fits_budget(list_cum, l_need, budget, factor=factor))
        if not fits:
            overflowed = True
            plan.closed_list_ids.add(lid)
            active_to_close = [s for s in (slots_by_lid.get(lid) or []) if s.get("active")]
            if active_to_close or not was_shortage_closed:
                plan.toggles.append(
                    ListToggle(
                        village_id=int(village_id),
                        list_id=int(lid),
                        list_name=lname,
                        action="close",
                        reason=SHORTAGE_CLOSE_REASON,
                        slots=active_to_close,
                        need=l_need,
                    )
                )
        else:
            _add_need(list_cum, l_need)
            plan.open_list_ids.add(lid)
            # Reopen rows in this list that were closed for troop_shortage_tier (whole-list reopen).
            inactive_to_open = [
                s for s in l_slots
                if not s.get("active")
                and (
                    was_shortage_closed
                    or str((closed_map.get(_row_key(s)) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON
                )
            ]
            if inactive_to_open or was_shortage_closed:
                plan.toggles.append(
                    ListToggle(
                        village_id=int(village_id),
                        list_id=int(lid),
                        list_name=lname,
                        action="open",
                        reason=SHORTAGE_CLOSE_REASON,
                        slots=inactive_to_open,
                        need=l_need,
                    )
                )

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
) -> dict[str, Any]:
    """Atomically move a row from from_list to to_list: add + readback-verify BEFORE delete.

    Respects in-transit waves (onlyLosses=True): when running > 0, deactivates the source row
    and defers the move until troops return so no duplicate or loss occurs.
    """
    from travian.modules.target_admission import write_decision
    from travian.modules import troop_gateway

    x = int(slot["x"])
    y = int(slot["y"])
    from_sid = slot.get("slot_id")
    running = int(slot.get("running") or slot.get("running_attacks") or 0)

    decision = write_decision(
        page, x, y, operation="move", list_id=int(to_list_id),
        list_name=str(to_list_name), target_id=slot.get("target_id"),
    )
    if decision.blocked:
        return {"ok": False, "moved": False, "reason": f"admission:{decision.reason}"}

    if deactivate_fn is None:
        from travian.modules.farm_list import deactivate_slot
        deactivate_fn = deactivate_slot

    if running > 0:
        if slot.get("active") and from_sid is not None:
            deactivate_fn(page, int(from_list_id), from_sid)
            slot["active"] = False
        return {"ok": False, "moved": False, "deferred_running": True, "reason": "in_transit"}

    # Enforce attack<60 >= 2 floor and village affordability via troop_gateway.
    troops = _clean_troops(slot.get("troops"))
    if not troops:
        return {"ok": False, "moved": False, "reason": "no_troops"}

    if add_fn is None:
        from travian.modules.farm_disposition import _add_row
        def _default_add(p, lid, tx, ty, tr, act):
            with troop_gateway.write_reason("tier_atomic_move"):
                ok = _add_row(p, int(lid), int(tx), int(ty), dict(tr))
            return bool(ok)
        add_fn = _default_add

    if verify_fn is None:
        def _default_verify(p, lid, tx, ty):
            cur = troop_gateway.read_row(p, int(lid), x=int(tx), y=int(ty))
            return cur.get("slot_id") if cur and cur.get("found") else None
        verify_fn = _default_verify

    if delete_fn is None:
        from travian.modules.farm_disposition import _delete
        delete_fn = _delete

    # Step 1: Add to destination list FIRST (source row stays untouched if this fails!).
    try:
        added_ok = bool(add_fn(page, int(to_list_id), x, y, troops, bool(target_active)))
    except Exception as exc:
        return {"ok": False, "moved": False, "reason": f"add_error:{type(exc).__name__}"}

    # Step 2: Readback-verify destination row exists before touching source row.
    new_sid = verify_fn(page, int(to_list_id), x, y)
    if not new_sid:
        return {"ok": False, "moved": False, "reason": "add_not_verified" if added_ok else "add_failed"}

    # Ensure destination active state matches target_active.
    if not target_active:
        try:
            deactivate_fn(page, int(to_list_id), new_sid)
        except Exception:
            pass

    # Step 3: Now safe to delete from source list.
    deleted_ok = False
    if from_sid is not None:
        try:
            deleted_ok = bool(delete_fn(page, int(from_list_id), from_sid))
        except Exception:
            deleted_ok = False
        if not deleted_ok:
            # Never leave both active; deactivate source so it cannot double-send.
            try:
                deactivate_fn(page, int(from_list_id), from_sid)
            except Exception:
                pass
    return {
        "ok": True,
        "moved": True,
        "new_slot_id": str(new_sid),
        "source_deleted": deleted_ok,
    }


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

    # 2. Reorder lists per village first: oasis first, then non-oasis by efficiency descending.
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

    # 3. Whole-list close/open toggles immediately so near high-efficiency lists stop starving.
    toggles_done = 0
    for vid, plan in plans.items():
        for tg in plan.toggles:
            lid_s = str(tg.list_id)
            if tg.action == "close":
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

    # 4. Execute bounded atomic moves into auto-tier-low (capped by count & wall time).
    moves_done = 0
    move_started = time.monotonic()
    for vid, plan in plans.items():
        if moves_done >= max_moves or (time.monotonic() - move_started) >= MAX_TIER_MOVE_SECONDS:
            break
        to_lid = low_lid_by_vid.get(int(vid))
        if to_lid is None:
            continue
        for mv in plan.moves:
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
    return stats
