"""Unified optimizer for existing manual non-oasis farm lists.

Manages all non-oasis, non-auto-dead-* farm lists (e.g. dead, dead-h, dead-tt,
dead-tk, fat, fat-imp, >5000 tt, dead - cav<20, natar, next target):
  1. Hard-excludes ALL oasis lists and auto-dead-* lists (never touches them).
  2. Own-alliance (ASI) & own-player hard guard: deactivates immediately.
  3. Settler-only (t10) placeholder guard: deactivates immediately.
  4. Red/yellow sword lockout (lastRaid icon 2/3): deactivates immediately.
  5. Cross-list coordinate deduplication: keeps closer/better active row,
     deactivates duplicates across manual non-oasis lists.
  6. Zero-haul / cranny lockout: deactivates rows with repeated 0-haul raids
     (totalRaids >= 5 and avg_haul <= 5 and last_haul == 0, or 3+ consecutive 0s).
  7. Dynamic troop downsizing (respecting passive-defense zero-loss n_min) and
     gentle upsizing on consistently full green-sword rows.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from travian.modules.dead_farm_combat import (
    get_unit_stats,
    is_raiding_unit,
    min_troops_for_unit,
    solve_min_zero_loss_troops,
)
from travian.modules.dead_farm_map import DeadFarmStore, RaidMetrics, toroidal_distance
from travian.modules.farm_rules import is_oasis_row
from travian.modules.farm_send import _list_kind_for_priority

_RAID_UNIT_KEYS = ("t1", "t2", "t3", "t4", "t5", "t6")

_SKIP_LIST_SUBSTRINGS = (
    "oasis",
    "wood-crop",
    "brick-iron",
    "brick-icon",
    "spawn",
    "timer",
    "wait-scout",
    "wait scout",
    "觀察",
    "山洞大於倉庫",
)


def is_optimizable_manual_list(
    farm_list: dict[str, Any],
    slots: list[dict[str, Any]],
    *,
    managed_prefix: str = "auto-dead",
) -> bool:
    """Return True iff farm_list is a non-oasis, non-auto-dead-* manual raid list."""
    name = str(farm_list.get("name") or "").strip()
    low = name.lower()
    pref = (managed_prefix.strip("-") or "auto-dead").lower() + "-"
    if not low or low.startswith(pref):
        return False
    if low == "scout" or any(tok in low for tok in _SKIP_LIST_SUBSTRINGS):
        return False
    if _list_kind_for_priority(farm_list, slots) == "oasis":
        return False
    for sl in slots:
        if is_oasis_row(sl)[0]:
            return False
    return True


def _extract_last_raid_haul(slot: dict[str, Any]) -> int | None:
    """Extract last raid total loot from slot dict (or None if never raided)."""
    if slot.get("last_raid_haul") is not None:
        return int(slot["last_raid_haul"])
    rf = slot.get("raid_fields") or {}
    rr = rf.get("raidedResources")
    if rr is None and isinstance(slot.get("lastRaid"), dict):
        rr = (slot.get("lastRaid") or {}).get("raidedResources")
    if isinstance(rr, (int, float)):
        return int(rr)
    if isinstance(rr, dict):
        wood = rr.get("lumber") if rr.get("lumber") is not None else rr.get("wood")
        vals = [wood] if wood is not None else []
        vals += [rr.get(k) for k in ("clay", "iron", "crop") if rr.get(k) is not None]
        if vals:
            return sum(int(v or 0) for v in vals)
    return None


def _extract_last_raid_booty_max(slot: dict[str, Any]) -> int:
    if slot.get("last_raid_booty_max") is not None:
        return max(0, int(slot["last_raid_booty_max"] or 0))
    rf = slot.get("raid_fields") or {}
    try:
        return max(0, int(rf.get("bootyMax") or 0))
    except (TypeError, ValueError):
        return 0


def _slot_icon_code(slot: dict[str, Any]) -> str:
    icon = str(slot.get("icon") or "").strip()
    if icon in ("1", "2", "3"):
        return icon
    cls = str(slot.get("raid_class") or "")
    if "lost" in cls or "iReport3" in cls:
        return "3"
    if "withLosses" in cls or "iReport2" in cls:
        return "2"
    if "withoutLosses" in cls or "iReport1" in cls:
        return "1"
    return icon


def _single_raiding_unit(troops: dict[str, Any]) -> tuple[str | None, int, bool]:
    """Return (unit_key, count, is_settler_only).

    If multiple unit types are present or non-raiding units (other than settler-only),
    returns (None, total_count, False).
    """
    pos = {str(k): int(v) for k, v in (troops or {}).items() if int(v or 0) > 0}
    if not pos:
        return None, 0, False
    if set(pos.keys()) == {"t10"}:
        return "t10", pos["t10"], True
    if len(pos) == 1:
        k, v = next(iter(pos.items()))
        if k in _RAID_UNIT_KEYS:
            return k, v, False
    return None, sum(pos.values()), False


def _raiding_units_map(troops: dict[str, Any]) -> tuple[dict[str, int], bool, bool]:
    """Return (raiding_units_map, is_settler_only, has_special_units)."""
    pos = {str(k): int(v) for k, v in (troops or {}).items() if int(v or 0) > 0}
    if not pos:
        return {}, False, False
    if set(pos.keys()) == {"t10"}:
        return {}, True, True
    if any(k not in _RAID_UNIT_KEYS for k in pos):
        return {}, False, True
    return pos, False, False


def _dedupe_raid_rows(rows: list[Any]) -> list[Any]:
    """Collapse duplicate whole-second game raid_history rows for the same raid timestamp."""
    out: list[Any] = []
    seen: set[tuple[float, int]] = set()
    for r in rows:
        raided_at = float(r["raided_at"] or 0)
        haul = int(r["haul_total"] or 0)
        if raided_at > 0 and raided_at == int(raided_at):
            sig = (raided_at, haul)
            if sig in seen:
                continue
            seen.add(sig)
        out.append(r)
    return out


def _consecutive_zero_raids(
    store: DeadFarmStore | None,
    server: str,
    target_village_id: int,
    *,
    limit: int = 5,
) -> int:
    """Count consecutive 0-haul raids from most recent deduplicated raid_history rows."""
    if store is None or not server or target_village_id <= 0:
        return 0
    try:
        with store._connect() as conn:
            rows = conn.execute(
                """
                SELECT haul_total, raided_at FROM raid_history
                WHERE server = ? AND village_id = ?
                ORDER BY raided_at DESC, id DESC
                LIMIT ?
                """,
                (server, int(target_village_id), int(limit) * 4),
            ).fetchall()
    except Exception:
        return 0
    streak = 0
    for r in _dedupe_raid_rows(rows)[: int(limit)]:
        if int(r["haul_total"] or 0) == 0:
            streak += 1
        else:
            break
    return streak


def _slot_has_running_attacks(slot: dict[str, Any] | None) -> bool:
    """Return True if a slot has in-flight waves or unknown running state.

    Deleting a slot with in-flight waves breaks Travian's link to onlyLosses=True
    and floods the inbox with green reports. Always deactivate first and delete
    only once running == 0.
    """
    if not isinstance(slot, dict):
        return False
    if slot.get("running_known") is False:
        return True
    try:
        if int(slot.get("running") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    rf = slot.get("raid_fields") or {}
    if isinstance(rf, dict):
        try:
            if int(rf.get("runningAttacks") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def _parse_slot_raid_unix(slot: dict[str, Any]) -> float:
    """Return last raid unix timestamp (> 1e9) if known, else 0.0."""
    for raw in (slot.get("raid_at"), (slot.get("raid_fields") or {}).get("lastRaidTime")):
        if raw is None or raw == "":
            continue
        try:
            val = float(raw)
            if val > 1_000_000_000:
                return val
        except (TypeError, ValueError):
            continue
    return 0.0


def _is_non_oasis_dedupe_list(
    farm_list: dict[str, Any],
    slots: list[dict[str, Any]],
    *,
    managed_prefix: str = "auto-dead",
) -> bool:
    """Return True for any active-tier non-oasis list (manual OR auto-dead-* active/probe).

    Excludes oasis lists and standby/failed/pending auto-dead-* lists so cross-list
    deduplication compares efficiency across ALL real raiding lists.
    """
    if is_optimizable_manual_list(farm_list, slots, managed_prefix=managed_prefix):
        return True
    name = str(farm_list.get("name") or "").strip().lower()
    pref = (managed_prefix.strip("-") or "auto-dead").lower() + "-"
    if not name.startswith(pref):
        return False
    if name in (f"{pref}waiting", f"{pref}pending", f"{pref}failed"):
        return False
    if _list_kind_for_priority(farm_list, slots) == "oasis":
        return False
    return True


@dataclass(frozen=True)
class ManualSlotAction:
    action: str  # "deactivate" | "delete" | "activate" | "update_troops"
    list_id: int
    list_name: str
    village_id: int
    slot_id: Any
    x: int
    y: int
    unit: str | None
    from_troops: int
    to_troops: int
    reason: str
    detail: str = ""
    from_troops_map: dict[str, int] | None = None
    to_troops_map: dict[str, int] | None = None


@dataclass(frozen=True)
class ManualOptimizationPlan:
    lists_inspected: int
    active_rows_inspected: int
    actions: list[ManualSlotAction]


def ingest_manual_slot_raids(
    page,
    store: DeadFarmStore,
    server: str,
    farm_lists: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    target_vid_by_coord: dict[tuple[int, int], int] | None = None,
    now: float | None = None,
    fetch_zero_haul_overviews: bool = True,
    max_zero_overview_fetches: int = 25,
) -> int:
    """Record live manual-list lastRaid snapshots into raid_history (idempotently).

    For active manual rows whose latest raid had 0 loot and fewer than 5 history
    samples in SQLite, optionally reads /report/overview?villageId=... (read-only)
    so repeated zero-haul / cranny targets are detected accurately on Cycle 1.
    """
    ts = time.time() if now is None else float(now)
    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)

    opt_lids: dict[int, dict] = {}
    for fl in farm_lists or []:
        if fl.get("id") is None:
            continue
        lid = int(fl["id"])
        if is_optimizable_manual_list(fl, rows_by_lid.get(lid, [])):
            opt_lids[lid] = fl

    recorded = 0
    zero_candidates: list[tuple[int, int, str]] = []
    coord_map = target_vid_by_coord or {}

    for lid, fl in opt_lids.items():
        lname = str(fl.get("name") or "").strip()
        svid = int(fl.get("village_id") or 0)
        for sl in rows_by_lid.get(lid, []):
            if not sl.get("active"):
                continue
            if sl.get("x") is None or sl.get("y") is None:
                continue
            xy = (int(sl["x"]), int(sl["y"]))
            tvid = int(sl.get("target_id") or coord_map.get(xy) or 0)
            if tvid <= 0:
                continue
            raid_at = str(sl.get("raid_at") or "").strip()
            last_haul = _extract_last_raid_haul(sl)
            booty_max = _extract_last_raid_booty_max(sl)
            icon = _slot_icon_code(sl)
            if raid_at and last_haul is not None and icon in ("1", "2", "3"):
                key = f"manual_slot_raid:{sl.get('slot_id')}:{raid_at}"
                if not store.is_scout_report_processed(server, key):
                    sword = "green" if icon == "1" else ("yellow" if icon == "2" else "red")
                    try:
                        r_ts = float(raid_at) if float(raid_at) > 1_000_000_000 else ts
                    except (TypeError, ValueError):
                        r_ts = ts
                    haul_val = max(0, int(last_haul))
                    with store._connect() as _dconn:
                        _dup = _dconn.execute(
                            "SELECT 1 FROM raid_history "
                            "WHERE server = ? AND village_id = ? AND raided_at = ? AND haul_total = ? AND sword_color = ? "
                            "LIMIT 1",
                            (server, int(tvid), float(r_ts), haul_val, sword),
                        ).fetchone()
                    if _dup:
                        store.mark_scout_report_processed(server, key, target_village_id=tvid, now=ts)
                    else:
                        store.record_raid(
                            server,
                            tvid,
                            haul_total=haul_val,
                            carry_capacity=max(0, int(booty_max)),
                            sword_color=sword,
                            farm_list_name=lname,
                            source_village_id=svid,
                            raided_at=r_ts,
                        )
                        store.mark_scout_report_processed(server, key, target_village_id=tvid, now=ts)
                        recorded += 1
                if last_haul == 0 and icon == "1":
                    m = store.get_raid_metrics(server, tvid, window_hours=168.0, now=ts)
                    if m.raid_count < 5:
                        zero_candidates.append((tvid, svid, lname))

    if fetch_zero_haul_overviews and page is not None and zero_candidates:
        from travian.automations.dead_farm import fetch_and_ingest_probe_raids

        recorded += fetch_and_ingest_probe_raids(
            page,
            store,
            server,
            zero_candidates,
            now=ts,
            max_targets=max_zero_overview_fetches,
        )

    return recorded


def _held_by_sword_reopen(holds: dict[str, Any] | None, lid: int, sl: dict, icon: str) -> bool:
    if not holds:
        return False
    key = f"{int(lid)}:{int(sl['x'])}:{int(sl['y'])}"
    raid_at = str(sl.get("raid_at") or "").strip()
    held = (holds.get("reopened_red") or {}).get(key)
    if isinstance(held, dict) and raid_at and str(held.get("raid_at") or "").strip() == raid_at:
        return True
    allowed = (holds.get("allow_yellow") or {}).get(key)
    if isinstance(allowed, dict) and icon == "2":
        return True
    if isinstance(allowed, dict) and icon == "3" and raid_at and str(allowed.get("raid_at") or "").strip() == raid_at:
        return True
    return False



def build_manual_optimization_plan(
    farm_lists: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    village_tribes: dict[int, int] | None = None,
    village_pops: dict[int, float] | None = None,
    village_coords: dict[int, tuple[int, int]] | None = None,
    village_surplus_budgets: dict[int, dict[str, int]] | None = None,
    village_owned_troops: dict[int, dict[str, int]] | None = None,
    snapshot_by_coord: dict[tuple[int, int], dict[str, Any]] | None = None,
    target_by_coord: dict[tuple[int, int], dict[str, Any]] | None = None,
    raid_metrics_by_vid: dict[int, RaidMetrics] | None = None,
    store: DeadFarmStore | None = None,
    server: str = "",
    own_alliance_ids: set[int] | None = None,
    own_player_ids: set[int] | None = None,
    locked_player_ids: set[int] | None = None,
    locked_coords: set[tuple[int, int]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    excluded_players: str | list[str] | tuple[str, ...] | set[str] | None = None,
    catapult_completed_at_by_vid: dict[int, float] | None = None,
    sword_reopen_holds: dict[str, Any] | None = None,
    downsize_avg_fill: float = 0.35,
    downsize_last_fill: float = 0.50,
    upsize_avg_fill: float = 0.90,
    upsize_last_fill: float = 0.90,
    zero_haul_min_raids: int = 5,
    zero_haul_max_avg: float = 5.0,
    zero_haul_consecutive: int = 3,
    max_upsize_step: int = 8,
    managed_prefix: str = "auto-dead",
    map_radius: int = 200,
) -> ManualOptimizationPlan:
    """Compute deterministic maintenance actions for all existing manual non-oasis lists.

    Full lifecycle management:
      1. Own-alliance (ASI) / own-player rows (active OR disabled): DELETE when
         running == 0, else deactivate until in-flight waves return.
      2. Active-row guards: settler placeholders, red/yellow sword lockout,
         player troop lockouts, excluded alliances/players, zero-haul/cranny lockout.
      3. Cross-list efficiency-based deduplication across ALL non-oasis lists
         (manual + active auto-dead-*): keep highest-efficiency row (surplus
         availability -> shortest travel time -> shortest distance -> active),
         and DELETE lower-efficiency manual duplicates when running == 0 (or
         deactivate while waves are in flight).
      4. Dynamic troop downsizing & gentle upsizing on active green-sword rows.
      5. Auto-enable (activate) eligible disabled rows when owning village has
         sufficient post-oasis surplus troops:
           - Green/unraided rows that are NOT cranny/player/alliance-locked.
           - Red/yellow sword rows ONLY once verified cleared (has_defenders == 0,
             no remaining Residence/Palace/CC > 0, fresh scout/catapult timestamp
             >= last raid time), upsizing to zero-loss floor n_min first if needed.
    """
    from travian.modules.dead_farm_catapult import select_target_building
    from travian.modules.dead_farm_planner import is_target_excluded

    tribes = village_tribes or {}
    vpops = village_pops or {}
    vcoords = village_coords or {}
    snaps = snapshot_by_coord or {}
    targets = target_by_coord or {}
    metrics_map = raid_metrics_by_vid or {}
    own_aids = {int(a) for a in (own_alliance_ids or set())}
    own_pids = {int(p) for p in (own_player_ids or set())}
    locked_pids = {int(p) for p in (locked_player_ids or set())}
    locked_xy = {(int(a), int(b)) for a, b in (locked_coords or set())}
    cata_done = {int(k): float(v) for k, v in (catapult_completed_at_by_vid or {}).items()}

    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)

    opt_lists: list[tuple[dict, list[dict]]] = []
    opt_lids: set[int] = set()
    dedupe_lists: list[tuple[dict, list[dict]]] = []
    for fl in farm_lists or []:
        if fl.get("id") is None:
            continue
        lid = int(fl["id"])
        lrows = rows_by_lid.get(lid, [])
        if is_optimizable_manual_list(fl, lrows, managed_prefix=managed_prefix):
            opt_lists.append((fl, lrows))
            opt_lids.add(lid)
            dedupe_lists.append((fl, lrows))
        elif _is_non_oasis_dedupe_list(fl, lrows, managed_prefix=managed_prefix):
            dedupe_lists.append((fl, lrows))

    actions: list[ManualSlotAction] = []
    deactivated_keys: set[tuple[int, Any]] = set()
    deleted_keys: set[tuple[int, Any]] = set()
    active_count = 0

    def _is_own_or_asi(snap: dict, tgt: dict) -> tuple[bool, Any, Any, str]:
        aid = snap.get("alliance_id") if snap.get("alliance_id") is not None else tgt.get("alliance_id")
        pid = snap.get("player_id") if snap.get("player_id") is not None else tgt.get("player_id")
        aname = str(snap.get("alliance_name") or tgt.get("alliance_name") or "").strip().upper()
        is_asi = (
            (aid is not None and int(aid) in own_aids)
            or (pid is not None and int(pid) in own_pids)
            or aname == "ASI"
        )
        return is_asi, aid, pid, aname

    def _is_excluded(snap: dict, tgt: dict) -> bool:
        if not excluded_alliances and not excluded_players:
            return False
        merged = {
            "alliance_id": snap.get("alliance_id") if snap.get("alliance_id") is not None else tgt.get("alliance_id"),
            "alliance_name": snap.get("alliance_name") or tgt.get("alliance_name") or "",
            "player_id": snap.get("player_id") if snap.get("player_id") is not None else tgt.get("player_id"),
            "player_name": snap.get("player_name") or tgt.get("player_name") or "",
        }
        return is_target_excluded(merged, excluded_alliances, excluded_players)

    def _is_zero_haul_cranny(sl: dict, tvid: int, tgt: dict) -> tuple[bool, str]:
        from travian.modules.observation_scout import is_cranny_blocked, observation_restarted_at

        if is_cranny_blocked(tgt):
            return True, f"db_obs_cranny={tgt.get('fail_reason')}"
        restarted_at = observation_restarted_at(tgt)
        if restarted_at > 0:
            if store is None or tvid <= 0:
                return False, "observation_restarted_grace"
            with store._connect() as _rc:
                _post_rows_raw = _rc.execute(
                    "SELECT haul_total, raided_at FROM raid_history WHERE server = ? AND village_id = ? "
                    "AND raided_at > ? ORDER BY raided_at DESC, id DESC LIMIT 80",
                    (server, int(tvid), restarted_at),
                ).fetchall()
            _post_rows = _dedupe_raid_rows(_post_rows_raw)[:40]
            if not _post_rows:
                return False, "observation_restarted_grace"
            _post_streak = 0
            for _pr in _post_rows:
                if int(_pr["haul_total"] or 0) == 0:
                    _post_streak += 1
                else:
                    break
            _post_avg = sum(int(_pr["haul_total"] or 0) for _pr in _post_rows) / len(_post_rows)
            if (
                _extract_last_raid_haul(sl) == 0
                and _post_streak >= 1
                and (
                    _post_streak >= zero_haul_consecutive
                    or (len(_post_rows) >= zero_haul_min_raids and _post_avg <= zero_haul_max_avg)
                )
            ):
                return True, f"post_restart_raids={len(_post_rows)} avg={_post_avg:.1f} streak0={_post_streak}"
            return False, "observation_restarted_grace"
        last_haul = _extract_last_raid_haul(sl)
        m = metrics_map.get(tvid) if tvid > 0 else None
        if last_haul == 0 and tgt:
            from travian.modules.observation_scout import _resources as _mfo_res, lootable_above_cranny as _mfo_loot
            _latest_raid_ts = max(
                float(_parse_slot_raid_unix(sl) or 0.0),
                float(getattr(m, "last_raid_at", 0.0) or 0.0) if m is not None else 0.0,
            )
            _loot_now = _mfo_loot(_mfo_res(tgt))
            _last_sc_ts = float(tgt.get("last_scout_at") or 0.0)
            _cata_ts = float(cata_done.get(tvid, 0.0))
            if _latest_raid_ts > 0.0 and (
                (_loot_now is not None and _loot_now > 0 and _last_sc_ts > _latest_raid_ts)
                or (_cata_ts > _latest_raid_ts and (_loot_now is None or _loot_now > 0))
            ):
                return False, "fresh_lootable_or_demolished"
        consec_zero = _consecutive_zero_raids(store, server, tvid, limit=max(zero_haul_consecutive, 5))
        latest_history_is_zero = (
            (consec_zero >= 1) if (store is not None and m is not None and m.raid_count > 0) else True
        )
        if (
            last_haul == 0
            and latest_history_is_zero
            and (
                (m is not None and m.raid_count >= zero_haul_min_raids and m.avg_haul <= zero_haul_max_avg)
                or consec_zero >= zero_haul_consecutive
            )
        ):
            return True, f"raids={m.raid_count if m else 0} avg={m.avg_haul if m else 0:.1f} streak0={consec_zero}"
        if last_haul == 0 and str(tgt.get("fail_reason") or "").startswith("zero_haul_cranny"):
            return True, f"db_cranny={tgt.get('fail_reason')}"
        return False, ""

    # Step 1: Scan all rows (active AND disabled) in opt_lists for ASI deletion & active-row guards
    surviving_active_by_coord: dict[tuple[int, int], list[tuple[dict, dict]]] = {}

    for fl, lrows in opt_lists:
        lid = int(fl["id"])
        lname = str(fl.get("name") or "").strip()
        svid = int(fl.get("village_id") or 0)
        for sl in lrows:
            if sl.get("x") is None or sl.get("y") is None or sl.get("slot_id") is None:
                continue
            x, y = int(sl["x"]), int(sl["y"])
            xy = (x, y)
            sid = sl["slot_id"]
            unit, cur_troops, is_settler_only = _single_raiding_unit(sl.get("troops") or {})
            snap = snaps.get(xy) or {}
            tgt = targets.get(xy) or {}
            tvid = int(sl.get("target_id") or snap.get("village_id") or tgt.get("village_id") or 0)

            # 1a. Own alliance (ASI) / own player hard guard (active OR disabled -> DELETE when safe)
            is_asi, aid, pid, aname = _is_own_or_asi(snap, tgt)
            if is_asi:
                if sl.get("active"):
                    active_count += 1
                if not _slot_has_running_attacks(sl):
                    actions.append(ManualSlotAction(
                        action="delete",
                        list_id=lid,
                        list_name=lname,
                        village_id=svid,
                        slot_id=sid,
                        x=x,
                        y=y,
                        unit=unit,
                        from_troops=cur_troops,
                        to_troops=0,
                        reason="own_alliance_asi",
                        detail=f"aid={aid} pid={pid} aname={aname}",
                    ))
                    deleted_keys.add((lid, sid))
                elif sl.get("active"):
                    actions.append(ManualSlotAction(
                        action="deactivate",
                        list_id=lid,
                        list_name=lname,
                        village_id=svid,
                        slot_id=sid,
                        x=x,
                        y=y,
                        unit=unit,
                        from_troops=cur_troops,
                        to_troops=0,
                        reason="own_alliance_asi",
                        detail=f"aid={aid} pid={pid} aname={aname} running={sl.get('running')}",
                    ))
                    deactivated_keys.add((lid, sid))
                else:
                    deactivated_keys.add((lid, sid))
                continue

            if not sl.get("active"):
                continue

            active_count += 1

            # 1b. Settler-only placeholder guard (e.g. next target t10=1)
            if is_settler_only:
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit="t10",
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="settler_placeholder",
                    detail="t10 settler-only row",
                ))
                deactivated_keys.add((lid, sid))
                continue

            # 1c. Red / yellow sword lockout
            icon = _slot_icon_code(sl)
            if icon in ("2", "3") and _held_by_sword_reopen(sword_reopen_holds, lid, sl, icon):
                # Reopened after a red sword: the displayed report is the same old one, so wait
                # for the new report before judging (same rule as farm_rules.farm_row_action).
                icon = "1"
            if icon in ("2", "3"):
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="sword_loss",
                    detail=f"icon={icon}",
                ))
                deactivated_keys.add((lid, sid))
                continue

            # 1d. Player troop lockout or excluded alliance/player
            if (pid is not None and int(pid) in locked_pids) or xy in locked_xy:
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="player_troop_locked",
                    detail=f"pid={pid}",
                ))
                deactivated_keys.add((lid, sid))
                continue

            if _is_excluded(snap, tgt):
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="excluded_target",
                    detail=f"aid={aid} pid={pid}",
                ))
                deactivated_keys.add((lid, sid))
                continue

            # 1e. Zero-haul / cranny lockout (freshness-guarded: never disable if latest raid looted > 0)
            is_cranny, cranny_detail = _is_zero_haul_cranny(sl, tvid, tgt)
            if is_cranny:
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="zero_haul_cranny",
                    detail=cranny_detail,
                ))
                deactivated_keys.add((lid, sid))
                continue

            surviving_active_by_coord.setdefault(xy, []).append((fl, sl))

    # Step 2: Cross-list efficiency-based deduplication across ALL non-oasis lists (active & disabled)
    all_by_coord: dict[tuple[int, int], list[tuple[dict, dict]]] = {}
    for fl, lrows in dedupe_lists:
        lid = int(fl["id"])
        for sl in lrows:
            if sl.get("x") is None or sl.get("y") is None or sl.get("slot_id") is None:
                continue
            sid = sl["slot_id"]
            if (lid, sid) in deleted_keys:
                continue
            _, _, is_settler = _single_raiding_unit(sl.get("troops") or {})
            if is_settler:
                continue
            xy = (int(sl["x"]), int(sl["y"]))
            all_by_coord.setdefault(xy, []).append((fl, sl))

    def _row_distance_and_travel_hours(fl_i: dict, sl_i: dict) -> tuple[float, float]:
        svid_i = int(fl_i.get("village_id") or 0)
        dist = 0.0
        try:
            dist = float(sl_i.get("distance") or 0.0)
        except (TypeError, ValueError):
            dist = 0.0
        if dist <= 0.0 and svid_i in vcoords and sl_i.get("x") is not None and sl_i.get("y") is not None:
            vx, vy = vcoords[svid_i]
            dist = toroidal_distance(vx, vy, int(sl_i["x"]), int(sl_i["y"]), map_radius=map_radius)
        if dist <= 0.0:
            dist = 9999.0
        tribe_i = int(tribes.get(svid_i) or 0)
        umap, _, _ = _raiding_units_map(sl_i.get("troops") or {})
        speeds = []
        if tribe_i and umap:
            for u in umap:
                st = get_unit_stats(tribe_i, u)
                if st and float(st.get("speed") or 0) > 0:
                    speeds.append(float(st["speed"]))
        slowest_speed = min(speeds) if speeds else 10.0
        return dist, dist / slowest_speed

    def _efficiency_rank(item: tuple[dict, dict]) -> tuple[int, float, float, int, int]:
        fl_i, sl_i = item
        svid_i = int(fl_i.get("village_id") or 0)
        dist, travel_hrs = _row_distance_and_travel_hours(fl_i, sl_i)
        has_troops_rank = 0
        if village_surplus_budgets is not None:
            vbud = village_surplus_budgets.get(svid_i)
            umap, _, _ = _raiding_units_map(sl_i.get("troops") or {})
            if sl_i.get("active"):
                has_troops_rank = 0
            elif vbud is not None and umap and all(int(vbud.get(u, 0)) >= c for u, c in umap.items()):
                has_troops_rank = 0
            elif vbud is not None:
                has_troops_rank = 1
        active_rank = 0 if sl_i.get("active") else 1
        return (has_troops_rank, round(travel_hrs, 4), round(dist, 4), active_rank, int(fl_i["id"]))

    dedupe_losers: set[tuple[int, Any]] = set()
    for xy, entries in all_by_coord.items():
        if len(entries) <= 1:
            continue
        ordered = sorted(entries, key=_efficiency_rank)
        winner_fl, winner_sl = ordered[0]
        w_dist, w_hrs = _row_distance_and_travel_hours(winner_fl, winner_sl)
        for loser_fl, loser_sl in ordered[1:]:
            lid = int(loser_fl["id"])
            sid = loser_sl["slot_id"]
            if lid not in opt_lids:
                continue
            if (lid, sid) in deleted_keys:
                continue
            dedupe_losers.add((lid, sid))
            unit, cur_troops, _ = _single_raiding_unit(loser_sl.get("troops") or {})
            detail = (
                f"kept={winner_fl.get('name')}@{winner_fl.get('village_id')}"
                f"(t={w_hrs:.2f}h,d={w_dist:.1f})"
            )
            if not _slot_has_running_attacks(loser_sl):
                if (lid, sid) in deactivated_keys:
                    # Replace any earlier deactivate with delete since running == 0
                    actions = [a for a in actions if not (a.list_id == lid and a.slot_id == sid and a.action == "deactivate")]
                actions.append(ManualSlotAction(
                    action="delete",
                    list_id=lid,
                    list_name=str(loser_fl.get("name") or "").strip(),
                    village_id=int(loser_fl.get("village_id") or 0),
                    slot_id=sid,
                    x=xy[0],
                    y=xy[1],
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="cross_list_duplicate",
                    detail=detail,
                ))
                deleted_keys.add((lid, sid))
            elif loser_sl.get("active") and (lid, sid) not in deactivated_keys:
                actions.append(ManualSlotAction(
                    action="deactivate",
                    list_id=lid,
                    list_name=str(loser_fl.get("name") or "").strip(),
                    village_id=int(loser_fl.get("village_id") or 0),
                    slot_id=sid,
                    x=xy[0],
                    y=xy[1],
                    unit=unit,
                    from_troops=cur_troops,
                    to_troops=0,
                    reason="cross_list_duplicate",
                    detail=f"{detail} running={loser_sl.get('running')}",
                ))
                deactivated_keys.add((lid, sid))

    # 6. Dynamic troop downsizing & gentle upsizing on surviving green-sword rows (single-unit AND multi-unit)
    for xy, entries in surviving_active_by_coord.items():
        for fl, sl in entries:
            lid = int(fl["id"])
            sid = sl["slot_id"]
            if (lid, sid) in deactivated_keys or (lid, sid) in deleted_keys or (lid, sid) in dedupe_losers:
                continue
            units_map, is_settler, has_special = _raiding_units_map(sl.get("troops") or {})
            if is_settler or has_special or not units_map:
                continue
            icon = _slot_icon_code(sl)
            if icon != "1":
                continue

            svid = int(fl.get("village_id") or 0)
            tribe = int(tribes.get(svid) or 0)
            if not tribe:
                continue

            last_haul = _extract_last_raid_haul(sl)
            if last_haul is None:
                continue
            booty_max = _extract_last_raid_booty_max(sl)

            snap = snaps.get(xy) or {}
            tgt = targets.get(xy) or {}
            tvid = int(sl.get("target_id") or snap.get("village_id") or tgt.get("village_id") or 0)
            m = metrics_map.get(tvid) if tvid > 0 else None

            def_scouted = (not tgt) or any(tgt.get(k) is not None for k in ("wall_level", "residence_level", "palace_level", "command_center_level"))
            wall_lv = int(tgt.get("wall_level") or 0)
            res_lv = int(tgt.get("residence_level") or 0)
            pal_lv = int(tgt.get("palace_level") or 0)
            cc_lv = int(tgt.get("command_center_level") or 0)
            own_acct_pop = float(sum(float(v or 0.0) for v in vpops.values()) or vpops.get(svid) or 500.0)
            def_pid = snap.get("player_id") if snap.get("player_id") is not None else tgt.get("player_id")
            def_acct_pop = (
                float(sum(float(s.get("population") or 0.0) for s in snaps.values() if s.get("player_id") == def_pid))
                if def_pid is not None
                else 0.0
            ) or float(tgt.get("population") or snap.get("population") or 50.0)

            if len(units_map) == 1:
                unit, cur_troops = next(iter(units_map.items()))
                stats = get_unit_stats(tribe, unit)
                carry = int((stats or {}).get("carry") or 0)
                if carry <= 0:
                    continue
                cur_cap = cur_troops * carry
                last_cap = booty_max if booty_max > 0 else cur_cap
                last_fill = float(last_haul) / float(max(1, last_cap))

                # Always solve, even with wall/residence 0: every village has base defence (10),
                # so low-attack units such as t1 need n_min >= 2. Unscouted manual targets have no
                # defence record and default to 0, which previously left n_min = 1 (t1=1 wiped).
                n_min = _zero_loss_floor(
                    attacker_tribe=tribe,
                    unit=unit,
                    defender_tribe=int(tgt.get("tribe_id") or snap.get("tribe_id") or 1),
                    wall_level=wall_lv,
                    residence_level=max(res_lv, pal_lv, cc_lv),
                    attacker_pop=own_acct_pop,
                    defender_pop=def_acct_pop,
                )

                want: int | None = None
                reason = ""
                detail = ""

                if cur_troops < n_min:
                    # Row already below the zero-loss floor (e.g. t1=1): restore it before anything else.
                    want = n_min
                    reason = "restore_below_n_min"
                    detail = f"cur={cur_troops} n_min={n_min}"
                elif m is not None and m.raid_count >= 2:
                    ref_haul = max(float(m.steady_haul if m.steady_haul is not None else m.avg_haul), float(last_haul))
                    avg_fill = float(m.avg_haul) / float(max(1, cur_cap))
                    if def_scouted and avg_fill < downsize_avg_fill and last_fill < downsize_last_fill and cur_troops > n_min:
                        cand = max(n_min, int(math.ceil(ref_haul / carry * 1.15)))
                        saved = cur_troops - cand
                        if saved >= 1 and (saved >= 2 or (saved / float(cur_troops)) >= 0.20):
                            want = cand
                            reason = "downsize_low_fill"
                            detail = f"avg_fill={avg_fill:.2f} last_fill={last_fill:.2f} ref={ref_haul:.0f} n_min={n_min}"
                    elif (
                        (
                            not m.any_red_or_yellow
                            or (
                                str(getattr(m, "last_raid_sword", "") or "").strip().lower() == "green"
                                and int(getattr(m, "recent_full_streak", 0) or 0) >= 2
                            )
                        )
                        and (
                            last_fill >= max(upsize_last_fill, 0.95)
                            or (int(getattr(m, "recent_full_streak", 0) or 0) >= 2 and last_fill >= 0.85)
                        )
                    ):
                        _streak = int(getattr(m, "recent_full_streak", 0) or 0)
                        _mult = 2.00 if _streak >= 5 else (1.50 if _streak >= 3 else 1.30)
                        cand = min(cur_troops + max_upsize_step, max(cur_troops + 1, int(math.ceil(cur_troops * _mult))))
                        if cand > cur_troops:
                            want = cand
                            reason = "upsize_full"
                            detail = f"avg_fill={avg_fill:.2f} last_fill={last_fill:.2f} streak={_streak}"
                else:
                    if def_scouted and last_fill < downsize_avg_fill and cur_troops > n_min:
                        cand = max(n_min, int(math.ceil(max(1.0, float(last_haul)) / carry * 1.25)))
                        saved = cur_troops - cand
                        if saved >= 1 and (saved >= 2 or (saved / float(cur_troops)) >= 0.20):
                            want = cand
                            reason = "downsize_low_fill_single"
                            detail = f"last={last_haul}/{last_cap}({last_fill:.2f}) n_min={n_min}"
                    elif last_fill >= 0.95:
                        cand = min(cur_troops + 2, max(cur_troops + 1, int(math.ceil(cur_troops * 1.25))))
                        if cand > cur_troops:
                            want = cand
                            reason = "upsize_full_single"
                            detail = f"last={last_haul}/{last_cap}({last_fill:.2f})"

                if want is not None and want != cur_troops:
                    actions.append(ManualSlotAction(
                        action="update_troops",
                        list_id=lid,
                        list_name=str(fl.get("name") or "").strip(),
                        village_id=svid,
                        slot_id=sid,
                        x=xy[0],
                        y=xy[1],
                        unit=unit,
                        from_troops=cur_troops,
                        to_troops=want,
                        reason=reason,
                        detail=detail,
                        from_troops_map={unit: cur_troops},
                        to_troops_map={unit: want},
                    ))
            else:
                unit_carries: dict[str, int] = {}
                for u in units_map:
                    st = get_unit_stats(tribe, u)
                    c = int((st or {}).get("carry") or 0)
                    if c <= 0:
                        unit_carries = {}
                        break
                    unit_carries[u] = c
                if not unit_carries:
                    continue
                cur_total = sum(units_map.values())
                cur_cap = sum(cnt * unit_carries[u] for u, cnt in units_map.items())
                last_cap = booty_max if booty_max > 0 else cur_cap
                last_fill = float(last_haul) / float(max(1, last_cap))

                # Same base-defence floor as single-unit rows: the wave is safe once its total
                # reaches the smallest single-unit zero-loss count (never below one per unit).
                min_sols = [
                    _zero_loss_floor(
                        attacker_tribe=tribe,
                        unit=u,
                        defender_tribe=int(tgt.get("tribe_id") or snap.get("tribe_id") or 1),
                        wall_level=wall_lv,
                        residence_level=max(res_lv, pal_lv, cc_lv),
                        attacker_pop=own_acct_pop,
                        defender_pop=def_acct_pop,
                    )
                    for u in units_map
                ]
                n_min_total = max(len(units_map), min(min_sols)) if min_sols else len(units_map)

                want_map: dict[str, int] | None = None
                reason = ""
                detail = ""
                if cur_total < n_min_total:
                    cand_map = dict(units_map)
                    while sum(cand_map.values()) < n_min_total:
                        cand_map[sorted(cand_map)[0]] += 1
                    want_map = cand_map
                    reason = "restore_below_n_min"
                    detail = f"cur={units_map} n_min={n_min_total}"
                elif m is not None and m.raid_count >= 2:
                    ref_haul = max(float(m.steady_haul if m.steady_haul is not None else m.avg_haul), float(last_haul))
                    avg_fill = float(m.avg_haul) / float(max(1, cur_cap))
                    if def_scouted and avg_fill < downsize_avg_fill and last_fill < downsize_last_fill and cur_total > n_min_total:
                        scale = max(0.0, (ref_haul * 1.15) / float(max(1, cur_cap)))
                        cand_map = {u: max(1, min(cnt, int(math.ceil(cnt * scale)))) for u, cnt in units_map.items()}
                        while sum(cand_map.values()) < n_min_total:
                            bumpable = [u for u in sorted(cand_map) if cand_map[u] < units_map[u]]
                            if not bumpable:
                                break
                            cand_map[bumpable[0]] += 1
                        saved = cur_total - sum(cand_map.values())
                        if saved >= 1 and (saved >= 2 or (saved / float(cur_total)) >= 0.20):
                            want_map = cand_map
                            reason = "downsize_low_fill_multi"
                            detail = f"avg_fill={avg_fill:.2f} last_fill={last_fill:.2f} ref={ref_haul:.0f} {units_map}->{cand_map}"
                    elif (
                        (
                            not m.any_red_or_yellow
                            or (
                                str(getattr(m, "last_raid_sword", "") or "").strip().lower() == "green"
                                and int(getattr(m, "recent_full_streak", 0) or 0) >= 2
                            )
                        )
                        and (
                            last_fill >= max(upsize_last_fill, 0.95)
                            or (int(getattr(m, "recent_full_streak", 0) or 0) >= 2 and last_fill >= 0.85)
                        )
                    ):
                        _streak = int(getattr(m, "recent_full_streak", 0) or 0)
                        _bump_pct = 0.50 if _streak >= 3 else 0.30
                        cand_map = dict(units_map)
                        added = 0
                        for u in sorted(units_map):
                            if added >= max_upsize_step:
                                break
                            bump = max(1, int(math.ceil(units_map[u] * _bump_pct)))
                            bump = min(bump, max_upsize_step - added)
                            cand_map[u] += bump
                            added += bump
                        if added > 0:
                            want_map = cand_map
                            reason = "upsize_full_multi"
                            detail = f"avg_fill={avg_fill:.2f} last_fill={last_fill:.2f} streak={_streak} {units_map}->{cand_map}"
                else:
                    if def_scouted and last_fill < downsize_avg_fill and cur_total > n_min_total:
                        scale = max(0.0, (max(1.0, float(last_haul)) * 1.25) / float(max(1, cur_cap)))
                        cand_map = {u: max(1, min(cnt, int(math.ceil(cnt * scale)))) for u, cnt in units_map.items()}
                        while sum(cand_map.values()) < n_min_total:
                            bumpable = [u for u in sorted(cand_map) if cand_map[u] < units_map[u]]
                            if not bumpable:
                                break
                            cand_map[bumpable[0]] += 1
                        saved = cur_total - sum(cand_map.values())
                        if saved >= 1 and (saved >= 2 or (saved / float(cur_total)) >= 0.20):
                            want_map = cand_map
                            reason = "downsize_low_fill_multi_single"
                            detail = f"last={last_haul}/{last_cap}({last_fill:.2f}) {units_map}->{cand_map}"
                    elif last_fill >= 0.95:
                        cand_map = dict(units_map)
                        added = 0
                        for u in sorted(units_map):
                            if added >= 2:
                                break
                            cand_map[u] += 1
                            added += 1
                        if added > 0:
                            want_map = cand_map
                            reason = "upsize_full_multi_single"
                            detail = f"last={last_haul}/{last_cap}({last_fill:.2f}) {units_map}->{cand_map}"

                if want_map is not None and want_map != units_map:
                    actions.append(ManualSlotAction(
                        action="update_troops",
                        list_id=lid,
                        list_name=str(fl.get("name") or "").strip(),
                        village_id=svid,
                        slot_id=sid,
                        x=xy[0],
                        y=xy[1],
                        unit=",".join(sorted(want_map.keys())),
                        from_troops=cur_total,
                        to_troops=sum(want_map.values()),
                        reason=reason,
                        detail=detail,
                        from_troops_map=dict(units_map),
                        to_troops_map=dict(want_map),
                    ))

    # 7. Inactive rows left below the zero-loss floor (e.g. t1=1 closed by a sword after being
    #    shrunk): raise their troops to the floor so a later re-enable cannot repeat the wipe.
    #    Troops only; the row stays inactive.

    # Step 4: Restore inactive rows below passive-defense n_min (existing safety floor)
    restored_keys: set[tuple[int, Any]] = set()
    for fl, lrows in opt_lists:
        lid = int(fl["id"])
        svid = int(fl.get("village_id") or 0)
        tribe = int(tribes.get(svid) or 0)
        if not tribe:
            continue
        for sl in lrows:
            if sl.get("active"):
                continue
            if sl.get("x") is None or sl.get("y") is None or sl.get("slot_id") is None:
                continue
            sid = sl["slot_id"]
            if (lid, sid) in deleted_keys or (lid, sid) in dedupe_losers:
                continue
            xy = (int(sl["x"]), int(sl["y"]))
            snap = snaps.get(xy) or {}
            tgt = targets.get(xy) or {}
            is_asi, _, pid, _ = _is_own_or_asi(snap, tgt)
            if is_asi:
                continue
            units_map, is_settler, has_special = _raiding_units_map(sl.get("troops") or {})
            if is_settler or has_special or not units_map:
                continue
            floors = [
                _zero_loss_floor(
                    attacker_tribe=tribe,
                    unit=u,
                    defender_tribe=int(tgt.get("tribe_id") or snap.get("tribe_id") or 1),
                    wall_level=int(tgt.get("wall_level") or 0),
                    residence_level=max(
                        int(tgt.get("residence_level") or 0),
                        int(tgt.get("palace_level") or 0),
                        int(tgt.get("command_center_level") or 0),
                    ),
                    attacker_pop=float(sum(float(v or 0.0) for v in vpops.values()) or vpops.get(svid) or 500.0),
                    defender_pop=(
                        float(sum(float(s.get("population") or 0.0) for s in snaps.values() if s.get("player_id") == pid))
                        if pid is not None
                        else 0.0
                    ) or float(tgt.get("population") or snap.get("population") or 50.0),
                )
                for u in units_map
            ]
            floor_total = max(len(units_map), min(floors))
            cur_total = sum(units_map.values())
            if cur_total >= floor_total:
                continue
            cand_map = dict(units_map)
            while sum(cand_map.values()) < floor_total:
                cand_map[sorted(cand_map)[0]] += 1
            single = len(units_map) == 1
            actions.append(ManualSlotAction(
                action="update_troops",
                list_id=lid,
                list_name=str(fl.get("name") or "").strip(),
                village_id=svid,
                slot_id=sid,
                x=xy[0],
                y=xy[1],
                unit=next(iter(units_map)) if single else ",".join(sorted(cand_map)),
                from_troops=cur_total,
                to_troops=sum(cand_map.values()),
                reason="restore_inactive_below_n_min",
                detail=f"cur={units_map} n_min={floor_total}",
                from_troops_map=None if single else dict(units_map),
                to_troops_map=None if single else dict(cand_map),
            ))
            restored_keys.add((lid, sid))

    # Step 5: Auto-activate eligible disabled rows when owning village has sufficient surplus troops
    if village_surplus_budgets is not None:
        rem_budget: dict[int, dict[str, int]] = {
            int(vid): {str(u): max(0, int(c or 0)) for u, c in (b or {}).items()}
            for vid, b in village_surplus_budgets.items()
        }
        # Collect candidates: (sort_key, fl, sl, req_units_map, activate_reason, detail, need_upsize_to)
        reopen_candidates: list[tuple[tuple[float, float, int], dict, dict, dict[str, int], str, str, int | None]] = []

        # Rows already copied to the observation list of the same source village are waiting to be
        # removed by farm disposition once their in-flight waves land; never reopen the original.
        from travian.modules.farm_disposition import is_cranny_list

        cranny_coords: set[tuple[int, int]] = set()
        obs_coords: set[tuple[int, int, int]] = set()
        obs_haul_back: set[tuple[int, int, int]] = set()
        for _fl in farm_lists or []:
            if _fl.get("id") is None:
                continue
            if is_cranny_list(_fl.get("name")):
                for _sl in rows_by_lid.get(int(_fl["id"]), []):
                    if _sl.get("x") is not None and _sl.get("y") is not None:
                        cranny_coords.add((int(_sl["x"]), int(_sl["y"])))
                continue
            if "觀察" not in str(_fl.get("name") or ""):
                continue
            _svid = _fl.get("village_id")
            if _svid is None:
                continue
            for _sl in rows_by_lid.get(int(_fl["id"]), []):
                if _sl.get("x") is not None and _sl.get("y") is not None:
                    obs_coords.add((int(_svid), int(_sl["x"]), int(_sl["y"])))
                    _h = _extract_last_raid_haul(_sl)
                    from travian.modules.observation_scout import is_cranny_blocked
                    _obs_tgt = targets.get((int(_sl["x"]), int(_sl["y"]))) or {}
                    if (
                        _h is not None
                        and _h > 0
                        and _slot_icon_code(_sl) not in ("2", "3")
                        and not is_cranny_blocked(_obs_tgt)
                    ):
                        # Latest wave brought loot: the observation copy is being removed, the
                        # original row returns to the normal surplus reopen logic.
                        obs_haul_back.add((int(_svid), int(_sl["x"]), int(_sl["y"])))

        for fl, lrows in opt_lists:
            lid = int(fl["id"])
            svid = int(fl.get("village_id") or 0)
            if svid not in rem_budget:
                continue
            tribe = int(tribes.get(svid) or 0)
            for sl in lrows:
                if sl.get("active"):
                    continue
                if sl.get("x") is None or sl.get("y") is None or sl.get("slot_id") is None:
                    continue
                sid = sl["slot_id"]
                if (lid, sid) in deleted_keys or (lid, sid) in deactivated_keys or (lid, sid) in dedupe_losers:
                    continue
                xy = (int(sl["x"]), int(sl["y"]))
                # Invariant: a coordinate present in 「觀察」 must never be active on another
                # farm list. Wait for farm_disposition to remove the observation copy first.
                if (svid, xy[0], xy[1]) in obs_coords:
                    continue
                if xy in cranny_coords:
                    continue
                snap = snaps.get(xy)
                # If snapshot_by_coord was provided and this coord is missing, target village is gone
                if snaps and snap is None:
                    continue
                snap = snap or {}
                tgt = targets.get(xy) or {}
                is_asi, _, pid, _ = _is_own_or_asi(snap, tgt)
                if is_asi:
                    continue
                if (pid is not None and int(pid) in locked_pids) or xy in locked_xy:
                    continue
                if _is_excluded(snap, tgt):
                    continue
                units_map, is_settler, has_special = _raiding_units_map(sl.get("troops") or {})
                if is_settler or has_special or not units_map:
                    continue

                tvid = int(sl.get("target_id") or snap.get("village_id") or tgt.get("village_id") or 0)
                icon = _slot_icon_code(sl)
                dist, travel_hrs = _row_distance_and_travel_hours(fl, sl)
                last_haul = _extract_last_raid_haul(sl)

                from travian.modules.observation_scout import is_cranny_blocked
                if is_cranny_blocked(tgt):
                    continue
                if icon in ("2", "3"):
                    # Red/yellow sword row: ONLY reopen once verified defender-free and Residence/Palace/CC cleared
                    if not tgt:
                        continue
                    if tgt.get("has_defenders") != 0:
                        continue
                    def_scouted = any(
                        tgt.get(k) is not None
                        for k in ("wall_level", "residence_level", "palace_level", "command_center_level")
                    )
                    if not def_scouted:
                        continue
                    if select_target_building(tgt) is not None:
                        continue
                    slot_raid_at = _parse_slot_raid_unix(sl)
                    cleared_at = max(
                        float(tgt.get("last_scout_at") or 0.0),
                        float(cata_done.get(tvid, 0.0)),
                    )
                    if slot_raid_at > 0.0 and cleared_at < slot_raid_at:
                        continue
                    req_map = dict(units_map)
                    need_upsize: int | None = None
                    if len(units_map) == 1 and tribe:
                        u_only, cur_u = next(iter(units_map.items()))
                        own_acct_pop = float(sum(float(v or 0.0) for v in vpops.values()) or vpops.get(svid) or 500.0)
                        def_acct_pop = (
                            float(sum(float(s.get("population") or 0.0) for s in snaps.values() if s.get("player_id") == pid))
                            if pid is not None
                            else 0.0
                        ) or float(tgt.get("population") or snap.get("population") or 50.0)
                        n_min = _zero_loss_floor(
                            attacker_tribe=tribe,
                            unit=u_only,
                            defender_tribe=int(tgt.get("tribe_id") or snap.get("tribe_id") or 1),
                            wall_level=int(tgt.get("wall_level") or 0),
                            residence_level=0,
                            attacker_pop=own_acct_pop,
                            defender_pop=def_acct_pop,
                        )
                        if cur_u < n_min:
                            req_map[u_only] = n_min
                            if (lid, sid) not in restored_keys:
                                need_upsize = n_min
                    reopen_candidates.append((
                        (0.0, travel_hrs, lid),
                        fl,
                        sl,
                        req_map,
                        "cleared_sword_reopen",
                        f"icon={icon} wall={tgt.get('wall_level')} cleared_at={int(cleared_at)}",
                        need_upsize,
                    ))
                else:
                    # Green sword or unraided: skip only if genuinely cranny/zero-haul locked
                    is_cranny, _ = _is_zero_haul_cranny(sl, tvid, tgt)
                    if is_cranny:
                        continue
                    # Prioritize higher last_haul and shorter travel time
                    haul_score = -float(last_haul if last_haul is not None else 10)
                    reopen_candidates.append((
                        (haul_score, travel_hrs, lid),
                        fl,
                        sl,
                        dict(units_map),
                        "surplus_reopen",
                        f"icon={icon or 'none'} last_haul={last_haul} t={travel_hrs:.2f}h",
                        None,
                    ))

        reopen_candidates.sort(key=lambda item: item[0])
        for _, fl, sl, req_map, reason, detail, need_upsize in reopen_candidates:
            lid = int(fl["id"])
            lname = str(fl.get("name") or "").strip()
            svid = int(fl.get("village_id") or 0)
            sid = sl["slot_id"]
            x, y = int(sl["x"]), int(sl["y"])
            vbud = rem_budget.get(svid) or {}
            if not all(int(vbud.get(u, 0)) >= cnt for u, cnt in req_map.items()):
                # A legacy row can include a zero-carry scout unit (e.g. Teuton t4=1 with t6=1 on
                # dead-tk#2080) even when the owning village has 0 scouts. Drop unavailable scouts
                # whenever raiding units with carry > 0 remain so demolished targets can reopen.
                tribe_s = int(tribes.get(svid) or 0)
                dropped_scouts: list[str] = []
                if tribe_s and len(req_map) > 1:
                    kept_map: dict[str, int] = {}
                    for u_k, cnt_k in req_map.items():
                        st_k = get_unit_stats(tribe_s, u_k)
                        is_scout_u = bool(st_k) and (
                            str(st_k.get("category") or "") == "scout" or int(st_k.get("carry") or 0) <= 0
                        )
                        if is_scout_u and int(vbud.get(u_k, 0)) < int(cnt_k):
                            dropped_scouts.append(u_k)
                        else:
                            kept_map[u_k] = int(cnt_k)
                    if dropped_scouts and kept_map and all(
                        int((get_unit_stats(tribe_s, u_k) or {}).get("carry") or 0) > 0
                        for u_k in kept_map
                    ) and all(int(vbud.get(u_k, 0)) >= cnt_k for u_k, cnt_k in kept_map.items()):
                        single_k = len(kept_map) == 1
                        unit_k = next(iter(kept_map)) if single_k else ",".join(sorted(kept_map))
                        actions.append(ManualSlotAction(
                            action="update_troops",
                            list_id=lid,
                            list_name=lname,
                            village_id=svid,
                            slot_id=sid,
                            x=x,
                            y=y,
                            unit=unit_k,
                            from_troops=sum(req_map.values()),
                            to_troops=sum(kept_map.values()),
                            reason="surplus_reopen_drop_scout",
                            detail=f"dropped={','.join(sorted(dropped_scouts))} kept={kept_map}",
                            from_troops_map=dict(req_map),
                            to_troops_map=dict(kept_map),
                        ))
                        req_map = kept_map
                if not all(int(vbud.get(u, 0)) >= cnt for u, cnt in req_map.items()):
                    # An inactive green row can keep an oversized wave from an earlier loss
                    # (live dead-h@07-1C 16|101 t6=90, latest haul 29). Downsizing only touches
                    # active rows, so the oversized count never shrinks and the row stays off
                    # while the village surplus could staff a correctly sized wave.
                    if reason != "surplus_reopen" or len(req_map) != 1:
                        continue
                    u_only, cur_cnt = next(iter(req_map.items()))
                    avail = int(vbud.get(u_only, 0))
                    tribe_r = int(tribes.get(svid) or 0)
                    stats_r = get_unit_stats(tribe_r, u_only) if tribe_r else None
                    carry_r = int((stats_r or {}).get("carry") or 0)
                    if avail <= 0 or carry_r <= 0:
                        continue
                    snap_r = snaps.get((x, y)) or {}
                    tgt_r = targets.get((x, y)) or {}
                    n_min_r = _zero_loss_floor(
                        attacker_tribe=tribe_r,
                        unit=u_only,
                        defender_tribe=int(tgt_r.get("tribe_id") or snap_r.get("tribe_id") or 1),
                        wall_level=int(tgt_r.get("wall_level") or 0),
                        residence_level=max(
                            int(tgt_r.get("residence_level") or 0),
                            int(tgt_r.get("palace_level") or 0),
                            int(tgt_r.get("command_center_level") or 0),
                        ),
                        attacker_pop=float(sum(float(v or 0.0) for v in vpops.values()) or 500.0),
                        defender_pop=float(tgt_r.get("population") or snap_r.get("population") or 50.0),
                    )
                    haul_r = _extract_last_raid_haul(sl)
                    sized = max(n_min_r, int(math.ceil(max(1.0, float(haul_r or 0)) / carry_r * 1.25)))
                    sized = min(sized, cur_cnt, avail)
                    if sized < n_min_r or sized >= cur_cnt:
                        continue
                    actions.append(ManualSlotAction(
                        action="update_troops",
                        list_id=lid,
                        list_name=lname,
                        village_id=svid,
                        slot_id=sid,
                        x=x,
                        y=y,
                        unit=u_only,
                        from_troops=cur_cnt,
                        to_troops=sized,
                        reason="surplus_reopen_downsize",
                        detail=f"cur={cur_cnt} sized={sized} n_min={n_min_r} budget={avail} last_haul={haul_r}",
                    ))
                    req_map = {u_only: sized}
            for u, cnt in req_map.items():
                vbud[u] = max(0, int(vbud.get(u, 0)) - cnt)
            single = len(req_map) == 1
            unit_key = next(iter(req_map)) if single else ",".join(sorted(req_map))
            total_req = sum(req_map.values())
            if need_upsize is not None and single:
                cur_u = int((sl.get("troops") or {}).get(unit_key) or 0)
                actions.append(ManualSlotAction(
                    action="update_troops",
                    list_id=lid,
                    list_name=lname,
                    village_id=svid,
                    slot_id=sid,
                    x=x,
                    y=y,
                    unit=unit_key,
                    from_troops=cur_u,
                    to_troops=need_upsize,
                    reason="post_clear_upsize_nmin",
                    detail=f"cur={cur_u} n_min={need_upsize}",
                ))
            actions.append(ManualSlotAction(
                action="activate",
                list_id=lid,
                list_name=lname,
                village_id=svid,
                slot_id=sid,
                x=x,
                y=y,
                unit=unit_key,
                from_troops=0,
                to_troops=total_req,
                reason=reason,
                detail=detail,
                to_troops_map=None if single else dict(req_map),
            ))

    # Order actions:
    # 0-2: deactivations (ASI -> sword -> other)
    # 3:   deletions (ASI -> cross-list duplicates)
    # 4:   pre-activate n_min upsizes
    # 5:   activations (cleared sword & surplus reopen)
    # 6-7: troop downsizing (largest savings first), then upsizing
    def _act_priority(a: ManualSlotAction) -> tuple[int, int, int, str]:
        if a.reason == "own_alliance_asi":
            return (0, 0 if a.action == "delete" else 1, a.list_id, f"{a.x}|{a.y}")
        if a.action == "deactivate":
            p = 1 if a.reason == "sword_loss" else 2
            return (p, -a.from_troops, a.list_id, f"{a.x}|{a.y}")
        if a.action == "delete":
            return (3, 0, a.list_id, f"{a.x}|{a.y}")
        if a.action == "update_troops" and a.reason in ("restore_inactive_below_n_min", "post_clear_upsize_nmin", "surplus_reopen_downsize", "surplus_reopen_drop_scout"):
            return (4, 0, a.list_id, f"{a.x}|{a.y}")
        if a.action == "activate":
            p = 0 if a.reason == "cleared_sword_reopen" else 1
            return (5, p, a.list_id, f"{a.x}|{a.y}")
        saved = a.from_troops - a.to_troops
        return (6 if saved > 0 else 7, -saved, a.list_id, f"{a.x}|{a.y}")

    # Peter 2026-12-29: a row must never be set above what the source village can send.
    # Cap is home troops after oasis reserve (village_surplus_budgets). Once wall and
    # residence are gone, size by carry/loot, still capped by affordable troops.
    # 88|-74 on 21-2C was raised 434 -> 490 -> 506 while only ~16 t6 were home.
    if village_surplus_budgets:
        planned = {
            (int(a.list_id), str(a.slot_id)): a
            for a in actions
            if a.action == "update_troops"
        }
        drop_keys = set()
        extra = []
        for fl in farm_lists or []:
            if fl.get("id") is None or fl.get("village_id") is None:
                continue
            lid = int(fl["id"])
            if lid not in opt_lids:
                continue
            svid = int(fl["village_id"])
            budget = village_surplus_budgets.get(svid)
            owned = (village_owned_troops or {}).get(svid) or {}
            if isinstance(owned, dict) and any(int(v or 0) > 0 for v in owned.values()):
                # Cap and sizing use owned troops, not the momentary home count.
                # Home drops to ~0 while waves are out and previously cut full-bag rows to 2.
                budget = {str(u): max(0, int(c or 0)) for u, c in owned.items()}
            else:
                # No owned roster (21-2C / 7739 is absent from roster memory). The surplus
                # budget is the momentary home count and omits units that are out, which
                # cut full-bag rows such as -65|97 from t124 to 2. Do not cap from that.
                continue
            if not isinstance(budget, dict):
                continue
            tribe = int((village_tribes or {}).get(svid) or 0)
            for sl in rows_by_lid.get(lid, []):
                if not sl.get("active") or sl.get("slot_id") is None or sl.get("x") is None:
                    continue
                umap, _, _ = _raiding_units_map(sl.get("troops") or {})
                if not umap:
                    continue
                # 2026-12-29 cap_to_affordable filled small manual rows up to the whole
                # affordable stock (for example 74|119 t1=18 -> t1=1816). Restore the
                # pre-cap count when the row is still sitting on that inflated value.
                _restore = {
                    (74, 119): ("t1", 18, 1816),
                    (4, 94): ("t1", 14, 1816),
                    (66, 104): ("t1", 6, 1816),
                    (47, 42): ("t1", 4, 1816),
                    (-58, 78): ("t1", 3, 1816),
                    (-76, 75): ("t1", 3, 1816),
                    (-80, 73): ("t1", 3, 1816),
                    (-91, 67): ("t1", 3, 1816),
                    (131, -46): ("t4", 16, 730),
                }
                _rk = (int(sl["x"]), int(sl["y"]))
                _rv = _restore.get(_rk)
                if _rv and len(umap) == 1 and int(umap.get(_rv[0]) or 0) == _rv[2]:
                    _ru, _rn, _inflated = _rv
                    _afford = int(budget.get(_ru, 0) or 0)
                    if _afford > 0:
                        _rn = min(_rn, _afford)
                    if _rn > 0 and _rn < _inflated:
                        extra.append(ManualSlotAction(
                            action="update_troops",
                            list_id=lid,
                            list_name=str(fl.get("name") or "").strip(),
                            village_id=svid,
                            slot_id=sl["slot_id"],
                            x=int(sl["x"]),
                            y=int(sl["y"]),
                            unit=_ru,
                            from_troops=_inflated,
                            to_troops=_rn,
                            reason="restore_cap_regression",
                            detail=f"restore inflated {_ru}{_inflated} -> {_ru}{_rn}",
                            from_troops_map={_ru: _inflated},
                            to_troops_map={_ru: _rn},
                        ))
                        continue
                # Rows cut to a token count by the momentary home budget. Restore the
                # count recorded before that cut, but only while the row is still on the cut value.
                _cut = {
                    (-71, -99): ("t1", 83, 2),
                    (-87, 56): ("t1", 48, 2),
                    (-70, -16): ("t1", 46, 2),
                    (-87, -102): ("t1", 46, 2),
                    (-98, -15): ("t1", 38, 2),
                    (67, 109): ("t1", 38, 2),
                    (-64, 85): ("t1", 32, 2),
                    (-65, 97): ("t1", 24, 2),
                    (-66, 93): ("t1", 24, 2),
                    (74, 119): ("t1", 24, 2),
                    (-77, 62): ("t1", 23, 2),
                    (109, -98): ("t1", 23, 2),
                    (4, 94): ("t1", 19, 2),
                    (157, -65): ("t1", 15, 2),
                    (94, 122): ("t1", 15, 2),
                    (66, 104): ("t1", 8, 2),
                    (-138, 75): ("t1", 6, 2),
                    (-147, -176): ("t1", 6, 2),
                    (47, 42): ("t1", 6, 2),
                    (-91, 67): ("t1", 4, 2),
                    (-101, 73): ("t1", 3, 2),
                    (-102, 83): ("t1", 3, 2),
                    (-107, 49): ("t1", 3, 2),
                    (-34, 140): ("t1", 3, 2),
                    (-36, 136): ("t1", 3, 2),
                    (-80, 73): ("t1", 3, 2),
                    (88, -74): ("t1", 34, 3),
                    (-69, -11): ("t2", 1, 2),
                    (140, 96): ("t2", 1, 2),
                }
                _cv = _cut.get(_rk)
                if False and _cv and len(umap) == 1 and 0 < int(umap.get(_cv[0]) or 0) < _cv[1] and int(umap.get(_cv[0]) or 0) <= max(_cv[2], 3):
                    _cu, _orig, _cut_to = _cv
                    _now = int(umap.get(_cu) or 0)
                    _afford = int(budget.get(_cu, 0) or 0)
                    _to = _orig if _afford <= 0 else min(_orig, _afford)
                    if _to > _now:
                        extra.append(ManualSlotAction(
                            action="update_troops",
                            list_id=lid,
                            list_name=str(fl.get("name") or "").strip(),
                            village_id=svid,
                            slot_id=sl["slot_id"],
                            x=int(sl["x"]),
                            y=int(sl["y"]),
                            unit=_cu,
                            from_troops=_now,
                            to_troops=_to,
                            reason="restore_home_cap_cut",
                            detail=f"restore momentary home cap {_cu}{_now} -> {_cu}{_to}",
                            from_troops_map={_cu: _now},
                            to_troops_map={_cu: _to},
                        ))
                        continue
                key = (lid, str(sl["slot_id"]))
                prev = planned.get(key)
                if prev is not None and prev.to_troops_map:
                    umap = {str(u): int(c) for u, c in prev.to_troops_map.items() if int(c or 0) > 0}
                elif prev is not None and prev.unit and "," not in str(prev.unit):
                    umap = {str(prev.unit): int(prev.to_troops)}
                over = False
                for u, cnt in umap.items():
                    afford = int(budget.get(u, 0) or 0)
                    # A zero affordable count means this unit cannot be sent.
                    # Requiring afford > 0 left rows such as 88|-74 t6=506 unchanged
                    # when that unit's surplus was 0 or the budget omitted it.
                    if int(cnt) > afford:
                        over = True
                if not over:
                    # Demolished targets with lootable resources should carry that loot,
                    # capped by affordable troops. Do not leave repeated full bags small.
                    _tgt = (target_by_coord or {}).get((int(sl["x"]), int(sl["y"]))) or {}
                    _wall = int(_tgt.get("wall_level") or 0)
                    _resb = max(int(_tgt.get("residence_level") or 0), int(_tgt.get("palace_level") or 0), int(_tgt.get("command_center_level") or 0))
                    if _wall <= 0 and _resb <= 0 and len(umap) == 1:
                        from travian.modules.observation_scout import _resources as _cap_res, lootable_above_cranny as _cap_loot
                        _loot = _cap_loot(_cap_res(_tgt)) if _tgt else None
                        _u = next(iter(umap))
                        _st = get_unit_stats(tribe, _u) if tribe else None
                        _carry = int((_st or {}).get("carry") or 0)
                        _afford = int(budget.get(_u, 0) or 0)
                        if (not _loot) and _carry > 0:
                            _bmax = _extract_last_raid_booty_max(sl)
                            _got = _extract_last_raid_haul(sl)
                            if _bmax > 0 and _got is not None and int(_got) >= int(_bmax * 0.98):
                                _loot = _bmax
                        if _loot and _loot > 0 and _carry > 0:
                            _need = max(1, (int(_loot) + _carry - 1) // _carry)
                            if _afford > 0:
                                _need = min(_need, _afford)
                            if _afford < _need or _afford <= 0:
                                _alt = None
                                _alt_n = 0
                                _alt_carry = 0
                                for _au, _ac in budget.items():
                                    _acn = int(_ac or 0)
                                    if _acn <= 0 or str(_au) == _u:
                                        continue
                                    _ast = get_unit_stats(tribe, str(_au)) if tribe else None
                                    if not _ast or not is_raiding_unit(tribe, str(_au)):
                                        continue
                                    _acarry = int(_ast.get("carry") or 0)
                                    if _acarry <= 0:
                                        continue
                                    _aneed = max(1, (int(_loot) + _acarry - 1) // _acarry)
                                    _aneed = min(_aneed, _acn)
                                    if _acarry * _aneed > _alt_carry:
                                        _alt = str(_au)
                                        _alt_n = _aneed
                                        _alt_carry = _acarry * _aneed
                                if _alt and _alt_n > 0:
                                    extra.append(ManualSlotAction(
                                        action="update_troops",
                                        list_id=lid,
                                        list_name=str(fl.get("name") or "").strip(),
                                        village_id=svid,
                                        slot_id=sl["slot_id"],
                                        x=int(sl["x"]),
                                        y=int(sl["y"]),
                                        unit=_alt,
                                        from_troops=int(umap[_u]),
                                        to_troops=_alt_n,
                                        reason="switch_unit_for_carry",
                                        detail=f"lootable={_loot} from {_u}{int(umap[_u])} affordable={_afford} to {_alt}{_alt_n}",
                                        from_troops_map={_u: int(umap[_u])},
                                        to_troops_map={_alt: _alt_n},
                                    ))
                                    continue
                            if _need > int(umap[_u]) and _afford > 0:
                                extra.append(ManualSlotAction(
                                    action="update_troops",
                                    list_id=lid,
                                    list_name=str(fl.get("name") or "").strip(),
                                    village_id=svid,
                                    slot_id=sl["slot_id"],
                                    x=int(sl["x"]),
                                    y=int(sl["y"]),
                                    unit=_u,
                                    from_troops=int(umap[_u]),
                                    to_troops=_need,
                                    reason="upsize_lootable_carry",
                                    detail=f"lootable={_loot} carry={_carry} affordable={_afford}",
                                    from_troops_map={_u: int(umap[_u])},
                                    to_troops_map={_u: _need},
                                ))
                    continue
                # Prefer the affordable raiding unit that can carry the most.
                best_u = None
                best_carry = -1
                best_n = 0
                for u, afford in budget.items():
                    afford_n = int(afford or 0)
                    if afford_n <= 0:
                        continue
                    st = get_unit_stats(tribe, str(u)) if tribe else None
                    if not st or not is_raiding_unit(tribe, str(u)):
                        continue
                    carry = int(st.get("carry") or 0) * afford_n
                    if carry > best_carry:
                        best_carry = carry
                        best_u = str(u)
                        best_n = afford_n
                if not best_u or best_n <= 0:
                    continue
                # Keep the row's current carry demand. Do not fill the whole affordable
                # army when the current unit is simply missing from the surplus budget.
                cur_carry = 0
                for u, cnt in umap.items():
                    st = get_unit_stats(tribe, str(u)) if tribe else None
                    cur_carry += int((st or {}).get("carry") or 0) * int(cnt or 0)
                best_st = get_unit_stats(tribe, best_u) if tribe else None
                best_unit_carry = int((best_st or {}).get("carry") or 0)
                if best_unit_carry > 0 and cur_carry > 0:
                    need_n = max(1, (cur_carry + best_unit_carry - 1) // best_unit_carry)
                    best_n = min(best_n, need_n)
                # If the current unit itself is still affordable, never switch upward.
                same_unit = None
                if len(umap) == 1:
                    same_unit = next(iter(umap))
                if same_unit and int(budget.get(same_unit, 0) or 0) > 0:
                    same_cap = min(int(umap[same_unit]), int(budget.get(same_unit, 0) or 0))
                    # If this unit can only cover a token force, switch to a unit the
                    # village actually owns in quantity, sized by the same carry need.
                    if same_cap >= max(3, int(umap[same_unit]) // 2) or best_u == same_unit:
                        best_u = same_unit
                        best_n = same_cap
                    elif best_unit_carry > 0 and cur_carry > 0:
                        best_n = min(int(budget.get(best_u, 0) or 0), max(1, (cur_carry + best_unit_carry - 1) // best_unit_carry))
                if best_n <= 0:
                    continue
                cur_total = sum(int(v or 0) for v in umap.values())
                # Cap only when this row asks for more of its unit than the village owns
                # in total (home + away). Never shrink a row because troops are currently out.
                if best_n < cur_total:
                    _owned_cap = None
                    if len(umap) == 1:
                        _ou = next(iter(umap))
                        _owned_cap = int(budget.get(_ou, 0) or 0)
                        if int(umap[_ou]) <= _owned_cap:
                            continue
                        best_u = _ou
                        best_n = _owned_cap
                        if best_n <= 0 or best_n >= int(umap[_ou]):
                            continue
                    else:
                        continue
                if best_n >= cur_total and best_u in umap and int(umap.get(best_u) or 0) == best_n:
                    continue
                if prev is not None:
                    drop_keys.add(key)
                extra.append(ManualSlotAction(
                    action="update_troops",
                    list_id=lid,
                    list_name=str(fl.get("name") or "").strip(),
                    village_id=svid,
                    slot_id=sl["slot_id"],
                    x=int(sl["x"]),
                    y=int(sl["y"]),
                    unit=best_u,
                    from_troops=cur_total,
                    to_troops=best_n,
                    reason="cap_to_affordable",
                    detail=f"cur={umap} affordable={best_u}{best_n} budget={budget}",
                    from_troops_map=dict(umap),
                    to_troops_map={best_u: best_n},
                ))
        if drop_keys:
            actions = [
                a for a in actions
                if not (a.action == "update_troops" and (int(a.list_id), str(a.slot_id)) in drop_keys)
            ]
        actions.extend(extra)
    # Restore rows still sitting below the count recorded before today's home-budget cuts.
    # Independent of surplus budgets so a missing momentary budget cannot skip the restore.
    _cut_restore = {
        (-71, -99): ("t1", 83),
        (-87, 56): ("t1", 48),
        (-70, -16): ("t1", 46),
        (-87, -102): ("t1", 46),
        (-98, -15): ("t1", 38),
        (67, 109): ("t1", 38),
        (-64, 85): ("t1", 32),
        (-65, 97): ("t1", 24),
        (-66, 93): ("t1", 24),
        (74, 119): ("t1", 24),
        (-77, 62): ("t1", 23),
        (109, -98): ("t1", 23),
        (4, 94): ("t1", 19),
        (157, -65): ("t1", 15),
        (94, 122): ("t1", 15),
        (66, 104): ("t1", 8),
        (-138, 75): ("t1", 6),
        (-147, -176): ("t1", 6),
        (47, 42): ("t1", 6),
        (-91, 67): ("t1", 4),
        (-101, 73): ("t1", 3),
        (-102, 83): ("t1", 3),
        (-107, 49): ("t1", 3),
        (-34, 140): ("t1", 3),
        (-36, 136): ("t1", 3),
        (-80, 73): ("t1", 3),
        (88, -74): ("t1", 34),
    }
    _already = {
        (int(a.list_id), str(a.slot_id))
        for a in actions
        if a.action == "update_troops" and a.reason == "restore_home_cap_cut"
    }
    _restore_extra = []
    for fl in farm_lists or []:
        if fl.get("id") is None or fl.get("village_id") is None:
            continue
        lid = int(fl["id"])
        if lid not in opt_lids:
            continue
        svid = int(fl["village_id"])
        owned = (village_owned_troops or {}).get(svid) or {}
        if not (isinstance(owned, dict) and any(int(v or 0) > 0 for v in owned.values())):
            continue
        for sl in rows_by_lid.get(lid, []):
            if sl.get("slot_id") is None or sl.get("x") is None or sl.get("y") is None:
                continue
            if (lid, str(sl["slot_id"])) in _already:
                continue
            umap, _, _ = _raiding_units_map(sl.get("troops") or {})
            if len(umap) != 1:
                continue
            rk = (int(sl["x"]), int(sl["y"]))
            cu = next(iter(umap))
            now = int(umap[cu])
            want_u = None
            want_n = 0
            spec = _cut_restore.get(rk)
            if spec and cu == spec[0] and 0 < now < spec[1] and now <= 3:
                want_u, want_n = spec
            elif rk == (88, -74) and cu == "t6" and 0 < now < 42:
                want_u, want_n = "t6", 42
            if not want_u:
                continue
            owned_n = int(owned.get(want_u, 0) or 0) if isinstance(owned, dict) else 0
            if owned_n > 0:
                want_n = min(want_n, owned_n)
            if want_n <= now:
                continue
            _restore_extra.append(ManualSlotAction(
                action="update_troops",
                list_id=lid,
                list_name=str(fl.get("name") or "").strip(),
                village_id=svid,
                slot_id=sl["slot_id"],
                x=int(sl["x"]),
                y=int(sl["y"]),
                unit=want_u,
                from_troops=now,
                to_troops=want_n,
                reason="restore_home_cap_cut",
                detail=f"restore pre-cut {want_u}{now} -> {want_u}{want_n}",
                from_troops_map={cu: now},
                to_troops_map={want_u: want_n},
            ))
    if _restore_extra:
        kept_restore = []
        drop = set()
        for ra in _restore_extra:
            key = (int(ra.list_id), str(ra.slot_id))
            bigger = [
                a for a in actions
                if a.action == "update_troops"
                and (int(a.list_id), str(a.slot_id)) == key
                and int(a.to_troops or 0) >= int(ra.to_troops or 0)
                and str(a.unit) == str(ra.unit)
            ]
            if bigger:
                continue
            drop.add(key)
            kept_restore.append(ra)
        if kept_restore:
            actions = [
                a for a in actions
                if not (a.action == "update_troops" and (int(a.list_id), str(a.slot_id)) in drop)
            ]
            actions.extend(kept_restore)
    actions.sort(key=_act_priority)
    return ManualOptimizationPlan(
        lists_inspected=len(opt_lists),
        active_rows_inspected=active_count,
        actions=actions,
    )




def _zero_loss_floor(
    *,
    attacker_tribe: int,
    unit: str,
    defender_tribe: int,
    wall_level: int,
    residence_level: int,
    attacker_pop: float,
    defender_pop: float,
) -> int:
    """Minimum zero-loss wave for one unit, including the base village defence when wall = 0."""
    floor = max(1, int(min_troops_for_unit(attacker_tribe, unit) or 1))
    sol = solve_min_zero_loss_troops(
        attacker_tribe=attacker_tribe,
        unit=unit,
        defender_tribe=defender_tribe,
        wall_level=wall_level,
        residence_level=residence_level,
        attacker_pop=attacker_pop,
        defender_pop=defender_pop,
    )
    if sol is None:
        return floor
    return max(floor, int(sol.n_min))

from travian.modules.farm_list_ui import (
    dom_click as _dom_click,
    edit_entry_dom_click as _edit_entry_dom_click,
    scroll_slot_into_dom as _scroll_slot_into_dom,
    slot_menu_dom_click as _slot_menu_dom_click,
)


def _edit_manual_slot_troops_ui(
    page,
    list_id: int,
    slot_id: Any,
    *,
    unit: str,
    troops: int,
    troops_map: dict[str, int] | None = None,
    diag_log: list[str] | None = None,
    allow_reload: bool = True,
) -> tuple[bool, str]:
    """In-place edit of a manual farm-list slot troop count (never deletes the slot).

    Delegates to the unified fast DOM-first write layer in farm_list_ui.py.
    """
    from travian.automations.dead_farm import _dismiss_open_dialogs
    from travian.modules.farm_list_ui import edit_slot_troops_ui

    target_map: dict[str, int] = (
        {str(u): max(1, int(cnt)) for u, cnt in troops_map.items() if int(cnt or 0) > 0}
        if troops_map
        else {str(unit): max(1, int(troops))}
    )
    if not target_map:
        return False, "empty_target_map"

    return edit_slot_troops_ui(
        page,
        int(list_id),
        slot_id,
        target_map=target_map,
        allow_reload=allow_reload,
        verify_dom=False,
        scroll_fn=_scroll_slot_into_dom,
        dismiss_dialogs_fn=_dismiss_open_dialogs,
        dom_click_fn=_dom_click,
        menu_dom_click_fn=_slot_menu_dom_click,
        entry_dom_click_fn=_edit_entry_dom_click,
    )

def apply_manual_optimization_plan(
    page,
    plan: ManualOptimizationPlan,
    *,
    farm_lists: list[dict[str, Any]] | None = None,
    slots: list[dict[str, Any]] | None = None,
    dry_run: bool = True,
    max_actions: int = 150,
    managed_prefix: str = "auto-dead",
    max_seconds: float = 120.0,
) -> dict[str, Any]:
    """Apply ManualOptimizationPlan in-game with strict oasis/auto-dead exclusion."""
    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "lists_inspected": plan.lists_inspected,
        "active_rows_inspected": plan.active_rows_inspected,
        "planned": len(plan.actions),
        "deactivated": 0,
        "deleted": 0,
        "activated": 0,
        "downsized": 0,
        "upsized": 0,
        "troops_saved": 0,
        "by_reason": {},
        "cleared_sword_reopened": [],
        "errors": [],
        "diag": [],
    }
    if dry_run or page is None or not plan.actions:
        return summary

    from travian.modules.farm_list import activate_slot, deactivate_slot, open_farm_lists
    from travian.automations.dead_farm import _delete_slot_ui

    # Double-check allowed list IDs right before UI mutation (defense-in-depth)
    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)
    allowed_lids: set[int] = set()
    if farm_lists is not None:
        for fl in farm_lists:
            if fl.get("id") is not None and is_optimizable_manual_list(
                fl, rows_by_lid.get(int(fl["id"]), []), managed_prefix=managed_prefix
            ):
                allowed_lids.add(int(fl["id"]))

    open_farm_lists(page, fresh=False)
    applied = 0
    consec_edit_fail = 0
    started_at = time.monotonic()
    # Run safety deactivates/deletes/activates and full-bag upsizes before routine downsizings,
    # grouping same-list edits together to avoid redundant list expand/scroll thrashing.
    def _act_prio(a: ManualSlotAction) -> tuple[int, int]:
        if a.action == "update_troops" and a.reason in ("cap_to_affordable", "restore_cap_regression", "restore_home_cap_cut"):
            p = 0
        elif a.action in ("deactivate", "delete"):
            p = 1
        elif a.action == "activate":
            p = 2
        elif a.action == "update_troops" and str(a.reason or "").startswith("upsize_"):
            p = 3
        else:
            p = 4
        return (p, int(a.list_id))

    for act in sorted(plan.actions, key=_act_prio):
        if applied >= max_actions:
            break
        if max_seconds > 0 and (time.monotonic() - started_at) >= max_seconds:
            break
        if farm_lists is not None and int(act.list_id) not in allowed_lids:
            continue
        try:
            if act.action == "deactivate":
                _scroll_slot_into_dom(page, int(act.list_id), act.slot_id)
                res = deactivate_slot(page, int(act.list_id), act.slot_id)
                if not res:
                    open_farm_lists(page, fresh=True)
                    res = deactivate_slot(page, int(act.list_id), act.slot_id)
                if res:
                    summary["deactivated"] += 1
                    summary["troops_saved"] += max(0, int(act.from_troops))
                    summary["by_reason"][act.reason] = summary["by_reason"].get(act.reason, 0) + 1
                    applied += 1
                else:
                    summary["errors"].append(f"deactivate:{act.list_name}:{act.x}|{act.y}:failed")
            elif act.action == "delete":
                # Defense-in-depth: never delete a slot that has in-flight waves
                live_match = next(
                    (
                        s for s in rows_by_lid.get(int(act.list_id), [])
                        if str(s.get("slot_id")) == str(act.slot_id)
                    ),
                    None,
                )
                if live_match is not None and _slot_has_running_attacks(live_match):
                    summary["errors"].append(f"delete_skipped_running:{act.list_name}:{act.x}|{act.y}")
                    continue
                ok = _delete_slot_ui(page, int(act.list_id), act.slot_id, diag_log=summary["diag"])
                if not ok:
                    open_farm_lists(page, fresh=True)
                    ok = _delete_slot_ui(page, int(act.list_id), act.slot_id, diag_log=summary["diag"])
                if ok:
                    summary["deleted"] += 1
                    summary["troops_saved"] += max(0, int(act.from_troops))
                    summary["by_reason"][act.reason] = summary["by_reason"].get(act.reason, 0) + 1
                    applied += 1
                else:
                    summary["errors"].append(f"delete:{act.list_name}:{act.x}|{act.y}:failed")
            elif act.action == "activate":
                _scroll_slot_into_dom(page, int(act.list_id), act.slot_id)
                res = activate_slot(page, int(act.list_id), act.slot_id)
                if not res:
                    open_farm_lists(page, fresh=True)
                    _scroll_slot_into_dom(page, int(act.list_id), act.slot_id)
                    res = activate_slot(page, int(act.list_id), act.slot_id)
                if res:
                    summary["activated"] += 1
                    summary["by_reason"][act.reason] = summary["by_reason"].get(act.reason, 0) + 1
                    if act.reason == "cleared_sword_reopen":
                        live_match = next(
                            (
                                s for s in rows_by_lid.get(int(act.list_id), [])
                                if str(s.get("slot_id")) == str(act.slot_id)
                            ),
                            None,
                        )
                        summary["cleared_sword_reopened"].append({
                            "list_id": int(act.list_id),
                            "x": int(act.x),
                            "y": int(act.y),
                            "icon": live_match.get("icon") if isinstance(live_match, dict) else None,
                            "color": live_match.get("color") if isinstance(live_match, dict) else None,
                            "raid_at": live_match.get("raid_at") if isinstance(live_match, dict) else None,
                        })
                    applied += 1
                else:
                    summary["errors"].append(f"activate:{act.list_name}:{act.x}|{act.y}:failed")
            elif act.action == "update_troops" and act.unit and act.to_troops > 0:
                if consec_edit_fail >= 5:
                    summary["errors"].append("edit:circuit_breaker_tripped")
                    break
                # _edit_manual_slot_troops_ui already performs at most one fresh reload on
                # menu/edit failure (allow_reload=True), so avoid a second 15-20s reload here.
                ok, fail_why = _edit_manual_slot_troops_ui(
                    page,
                    int(act.list_id),
                    act.slot_id,
                    unit=str(act.unit),
                    troops=int(act.to_troops),
                    troops_map=act.to_troops_map,
                    diag_log=summary["diag"],
                    allow_reload=True,
                )
                if ok:
                    consec_edit_fail = 0
                    delta = int(act.from_troops) - int(act.to_troops)
                    if delta > 0:
                        summary["downsized"] += 1
                        summary["troops_saved"] += delta
                    else:
                        summary["upsized"] += 1
                        summary["troops_saved"] += delta
                    summary["by_reason"][act.reason] = summary["by_reason"].get(act.reason, 0) + 1
                    applied += 1
                else:
                    consec_edit_fail += 1
                    summary["errors"].append(f"edit:{act.list_name}:{act.x}|{act.y}:{fail_why}")
        except Exception as exc:
            summary["errors"].append(f"{act.action}:{act.list_name}:{act.x}|{act.y}:{exc}")

    if summary["diag"]:
        print(f"dead_farm: manual_opt diag={summary['diag'][:2]}", flush=True)
    return summary
