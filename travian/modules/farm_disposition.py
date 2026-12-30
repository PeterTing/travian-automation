"""Disposition of switched-off farm-list rows (Peter 2026-12-23).

Rules for every farm list, oasis included:
1. A row whose target became a living player (player locked in player_troop_lockouts),
   our own alliance (ASI) or, for oasis lists, an occupied oasis / village is deleted.
   Rows with waves in flight are switched off and deleted once running == 0.
   KOALA (aid 29) may be raided but never catapulted; a locked KOALA player is locked like any other.
2. Rows kept for observation (Natars closed for zero-haul / cranny) move to the
   observation list "觀察" of their own source village. The observation row is created
   (switched off) before the original row is deleted.
3. Every other switched-off row is a special case with an explicit reason stored in
   farm_row_disposition, and the program manages it by that reason:
   - dead_farm_candidate: unlocked player village on a standby list
   - sword_pending_clear: red/yellow sword, waiting for scout / catapult / reopen
   - duplicate_pending_delete: lower-efficiency duplicate, deleted once running == 0
   - oasis_troop_plan: oasis closed by the troop plan, reopened from the front when troops allow
   - oasis_red_sword: oasis closed by a red sword whose latest report is still red
   - zero_haul_observation: a row on an observation list
"""
from __future__ import annotations
from travian.modules.troop_gateway import multi_add_gateway as _multi_add_troop_gateway

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from travian.browser_scheduler import ui_operation as _scheduled_ui_operation
from travian.modules.observation_scout import is_residence_demolished

OBSERVATION_LIST_NAME = "觀察"
CRANNY_LIST_NAME = "山洞大於倉庫"
CRANNY_LIST_OWNER_VILLAGE_ID = 18268  # 02 (enabled village hosting the single centralized list)
KOALA_ALLIANCE_ID = 29
KOALA_ALLIANCE_NAME = "KOALA"

REASON_LABELS = {
    "living_player_locked": "目標玩家已是活人（鎖定）→ 刪除",
    "living_player_observation": "目標玩家已鎖定，保留至觀察列（不停用以外的村莊不搶）",
    "natars_excluded": "exclude_natars 開啟，Natar 目標 → 刪除",
    "excluded_alliance": "聯盟設定為排除 → 刪除",
    "excluded_player": "玩家設定為排除 → 刪除",
    "own_alliance_asi": "目標已屬自己聯盟 ASI → 刪除",
    "oasis_occupied_or_village": "綠洲已被佔領或變成村莊 → 刪除",
    "zero_haul_observation": "零收成／待偵查，移至觀察列觀察",
    "cranny_gt_warehouse_hold": "山洞大於倉庫，移至專屬羊單存放（永不搶劫、永不拆）",
    "cranny_release_lootable": "偵查顯示至少有一項資源高於山洞，移出山洞大於倉庫回到待命／評估流程",
    "observation_restored_haul": "最新一波有收成，離開觀察列回到原羊單",
    "observation_demolished_leave": "行宮與城牆皆已拆除且非山洞大於倉庫，離開觀察列回到正式清單",
    "observation_demolished_wall": "行宮已拆除（城牆仍在），離開觀察列回到正式清單待拆牆／判斷山洞",
    "demolished_zero_haul_cooldown": "行宮與城牆皆已拆除，零收成冷卻中留在正式清單停用（不放回觀察）",
    "demolished_wall_pending": "行宮已拆除但城牆仍在，留在正式清單停用待拆牆（不放回觀察）",
    "dead_farm_candidate": "死村候選（玩家村莊未鎖定），留在待命清單",
    "sword_pending_clear": "紅／黃劍關閉，等待偵查／拆行宮後重開",
    "duplicate_pending_delete": "跨清單重複列（效率較低），在途波落地後刪除",
    "oasis_troop_plan": "綠洲兵力計畫暫時關閉，兵力足夠時由前面重開",
    "oasis_red_sword": "綠洲紅劍關閉，最新戰報仍是紅劍",
    "settler_placeholder": "拓荒者佔位列（t10），刻意保持關閉",
    "green_awaiting_surplus_reopen": "最新戰報已非紅／黃劍，回到正常剩餘兵力重開邏輯，等待來源村剩餘兵力足夠時重開",
    "unclassified_inactive": "停用但無法判定原因",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS farm_row_disposition (
    server TEXT NOT NULL,
    list_id INTEGER NOT NULL,
    slot_id INTEGER NOT NULL,
    list_name TEXT,
    source_village_id INTEGER,
    source_village TEXT,
    x INTEGER,
    y INTEGER,
    target_id INTEGER,
    active INTEGER,
    running INTEGER,
    disposition TEXT NOT NULL,
    reason TEXT NOT NULL,
    detail TEXT,
    first_seen REAL,
    updated_at REAL,
    PRIMARY KEY (server, list_id, slot_id)
)
"""


def is_observation_list(name: Any) -> bool:
    return str(name or "").strip() == OBSERVATION_LIST_NAME


def is_cranny_list(name: Any) -> bool:
    return str(name or "").strip() == CRANNY_LIST_NAME


def is_holding_list(name: Any) -> bool:
    return is_observation_list(name) or is_cranny_list(name)


def _conn(db_path: Path | str):
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute(_SCHEMA)
    return conn


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def running_attacks(slot: dict) -> bool:
    """Always False: Peter 2026-12-30 confirmed rows may be moved or deleted while troops are in transit."""
    return False
    if slot.get("running_known") is False:
        return True
    try:
        if int(slot.get("running") or 0) > 0:
            return True
    except (TypeError, ValueError):
        return True
    rf = slot.get("raid_fields") or {}
    if isinstance(rf, dict):
        try:
            if int(rf.get("runningAttacks") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    # A known zero in-flight count means the waves have landed. is_running can stay true
    # after the count drops to 0 and previously left duplicate rows undeleted.
    if slot.get("running") is not None:
        try:
            if int(slot.get("running") or 0) <= 0:
                return False
        except (TypeError, ValueError):
            pass
    return bool(slot.get("is_running"))


def admission_from_context(ctx: dict):
    """The round's central admission policy (also builds one for callers passing a plain context)."""
    from travian.modules.target_admission import TargetAdmissionPolicy
    policy = ctx.get("admission")
    if policy is not None:
        return policy
    from travian.store import load as _load
    try:
        _params = ((_load() or {}).get("params") or {}).get("dead_farm") or {}
    except Exception:
        _params = {}
    return TargetAdmissionPolicy(
        exclude_natars=bool(_params.get("exclude_natars", True)),
        owners=ctx.get("owners") or {},
        locked=set(ctx.get("locked") or ()),
        own_alliances={int(a) for a in ctx.get("own_aids") or ()} | {19},
        own_players={int(p) for p in ctx.get("own_pids") or ()},
    )


def _target_kind(slot: dict) -> str:
    """"oasis" (free oasis), "occupied_oasis", "village" or "natars"."""
    t = str(slot.get("target_type") or "").strip()
    if t == "3":
        return "oasis"
    if t == "2":
        return "occupied_oasis"
    name = str(slot.get("target_name") or "").strip()
    # target.type 0 covers both Natars villages and ordinary player villages on this server;
    # only the name tells them apart.
    if name.lower().startswith("natars") or "納塔" in name:
        return "natars"
    if t in ("0", "1"):
        return "village"
    if not name:
        return "oasis"
    return "village"


def _sword(slot: dict) -> str | None:
    from travian.modules.farm_rules import slot_color

    return slot_color(slot)


def load_context(db_path: Path | str, server: str, own_village_ids=()) -> dict[str, Any]:
    from travian.modules.dead_farm_map import DeadFarmStore
    from travian.modules.farm_owner_reports import effective_owners, owner_is_blocked

    server = server.rstrip("/")
    ctx: dict[str, Any] = {
        "owners": {}, "locked": set(), "targets": {}, "koala_pids": set(),
        "own_aids": set(), "own_pids": set(), "cata_inflight": set(), "cata_wall_inflight": set(),
        "demolished_vids": set(), "zero_streak": {}, "ever_hauled": set(),
    }
    try:
        ctx["owners"] = effective_owners(db_path, server)
    except Exception as exc:
        print(f"farm disposition owners lookup failed: {type(exc).__name__}", flush=True)
    store = DeadFarmStore(db_path)
    try:
        info = store.own_alliance(server, own_village_ids=list(own_village_ids or ()))
        ctx["own_aids"] = {int(a) for a in info.get("alliance_ids") or set()}
        ctx["own_pids"] = {int(p) for p in info.get("player_ids") or set()}
    except Exception:
        pass
    with _conn(db_path) as conn:
        try:
            for r in conn.execute(
                "SELECT DISTINCT player_id FROM player_troop_lockouts WHERE server = ? AND cleared_at IS NULL",
                (server,),
            ):
                ctx["locked"].add(int(r["player_id"]))
        except sqlite3.Error:
            pass
        try:
            for r in conn.execute(
                "SELECT village_id, state, fail_reason, has_defenders, wall_level, residence_level, palace_level, "
                "command_center_level, resources_json, last_scout_at FROM dead_farm_targets WHERE server = ?",
                (server,),
            ):
                ctx["targets"][int(r["village_id"])] = dict(r)
            ctx["targets_by_xy"] = {(int(r["x"]), int(r["y"])): ctx["targets"].get(int(r["village_id"]))
                                    for r in conn.execute("SELECT village_id, x, y FROM dead_farm_targets WHERE server = ?", (server,))}
        except sqlite3.Error:
            pass
        try:
            for r in conn.execute(
                "SELECT DISTINCT target_village_id, building_type FROM catapult_missions "
                "WHERE server = ? AND status = 'in_flight'",
                (server,),
            ):
                if r[0] is not None:
                    ctx["cata_inflight"].add(int(r[0]))
                    if str(r[1] or "") == "wall":
                        ctx["cata_wall_inflight"].add(int(r[0]))
        except sqlite3.Error:
            pass
        try:
            for r in conn.execute(
                "SELECT DISTINCT target_village_id FROM catapult_missions "
                "WHERE server = ? AND status = 'completed' AND result_level = 0 "
                "AND building_type IN ('residence', 'palace', 'command_center')",
                (server,),
            ):
                if r[0] is not None:
                    ctx["demolished_vids"].add(int(r[0]))
        except sqlite3.Error:
            pass
        try:
            for r in conn.execute(
                "SELECT DISTINCT village_id FROM raid_history WHERE server = ? "
                "AND (haul_wood + haul_clay + haul_iron) > 0",
                (server,),
            ):
                if r[0] is not None:
                    ctx["ever_hauled"].add(int(r[0]))
        except sqlite3.Error:
            pass
    from travian.modules.target_admission import load_policy
    policy = load_policy(db_path, server, own_village_ids=own_village_ids)
    policy.own_alliances |= set(ctx["own_aids"])
    policy.own_players |= set(ctx["own_pids"])
    ctx["admission"] = policy
    ctx["_owner_is_blocked"] = owner_is_blocked
    return ctx


def _latest_haul(slot: dict) -> int | None:
    try:
        from travian.modules.manual_farm_optimizer import _extract_last_raid_haul

        v = _extract_last_raid_haul(slot)
        return None if v is None else int(v)
    except Exception:
        v = slot.get("last_raid_haul")
        try:
            return None if v is None else int(v)
        except (TypeError, ValueError):
            return None


def _target_for_slot(ctx: dict, slot: dict) -> dict | None:
    tvid = _int(slot.get("target_id"), 0) or 0
    tgt = ctx["targets"].get(tvid) if tvid else None
    if tgt is None and slot.get("x") is not None and slot.get("y") is not None:
        tgt = ctx.get("targets_by_xy", {}).get((int(slot["x"]), int(slot["y"])))
    return tgt


def _is_cranny_exceeded(tgt: dict | None, ctx: dict | None = None) -> tuple[bool, str]:
    """True when a target is already stamped observation_cranny_gt_warehouse OR its
    stored resource scout proves cranny > warehouse_lower_bound without prior W/C/I haul."""
    if not tgt:
        return False, ""
    from travian.modules.observation_scout import (
        _resources,
        cranny_exceeds_warehouse,
        is_cranny_blocked,
        lootable_above_cranny,
    )

    res = _resources(tgt)
    loot = lootable_above_cranny(res)
    if loot is not None and loot > 0:
        return False, f"lootable={loot}>0"
    if is_cranny_blocked(tgt):
        return True, f"cranny_blocked fail={str(tgt.get('fail_reason') or '')[:60]}"
    if not res or res.get("cranny") is None:
        return False, ""
    tvid = _int(tgt.get("village_id"), 0) or 0
    ever_hauled = tvid in ((ctx or {}).get("ever_hauled") or set())
    skip, detail = cranny_exceeds_warehouse(res, ever_hauled=ever_hauled)
    return (True, detail) if skip else (False, "")


def _zero_haul(slot: dict, ctx: dict, db_path, server: str) -> bool:
    from travian.modules.observation_scout import is_cranny_blocked

    haul = slot.get("last_raid_haul")
    tvid = _int(slot.get("target_id"), 0) or 0
    tgt = _target_for_slot(ctx, slot) or {}
    if is_cranny_blocked(tgt):
        return True
    if haul is None:
        return False
    try:
        if int(haul) > 0:
            return False
    except (TypeError, ValueError):
        return False
    from travian.modules.observation_scout import observation_restarted_at

    restarted_at = observation_restarted_at(tgt)
    if str(tgt.get("fail_reason") or "").startswith("zero_haul_cranny"):
        return True
    # Fresh scout after the latest recorded raid with lootable > 0: do not hold behind stale
    # pre-scout/pre-demolition zero-haul raids (e.g. 65|122 wall demolished after earlier 0-hauls).
    last_scout_at = float(tgt.get("last_scout_at") or 0.0)
    if last_scout_at > 0.0 and tvid > 0:
        from travian.modules.observation_scout import lootable_above_cranny
        _rj_raw = tgt.get("resources_json")
        _rj_dict = None
        if isinstance(_rj_raw, dict):
            _rj_dict = _rj_raw
        elif _rj_raw:
            try:
                _parsed = json.loads(str(_rj_raw))
                if isinstance(_parsed, dict):
                    _rj_dict = _parsed
            except (TypeError, ValueError):
                _rj_dict = None
        _lootable = lootable_above_cranny(_rj_dict)
        if _lootable is not None and _lootable > 0:
            try:
                with _conn(db_path) as conn:
                    _lr = conn.execute(
                        "SELECT MAX(raided_at) FROM raid_history WHERE server = ? AND village_id = ?",
                        (server.rstrip("/"), tvid),
                    ).fetchone()
                _last_raid_at = float((_lr[0] if _lr else 0.0) or 0.0)
                if last_scout_at > _last_raid_at:
                    return False
            except sqlite3.Error:
                pass
    streak = None if restarted_at > 0 else ctx["zero_streak"].get(tvid)
    if streak is None:
        streak = 0
        count = 0
        total = 0
        try:
            with _conn(db_path) as conn:
                if restarted_at > 0:
                    rows = conn.execute(
                        "SELECT haul_total, raided_at FROM raid_history WHERE server = ? AND village_id = ? "
                        "AND raided_at > ? ORDER BY raided_at DESC, id DESC LIMIT 80",
                        (server.rstrip("/"), tvid, restarted_at),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT haul_total, raided_at FROM raid_history WHERE server = ? AND village_id = ? "
                        "ORDER BY raided_at DESC, id DESC LIMIT 80",
                        (server.rstrip("/"), tvid),
                    ).fetchall()
            seen_game: set[tuple[float, int]] = set()
            broke = False
            for r in rows:
                rat = float(r["raided_at"] or 0)
                h = int(r["haul_total"] or 0)
                if rat > 0 and rat == int(rat):
                    sig = (rat, h)
                    if sig in seen_game:
                        continue
                    seen_game.add(sig)
                if count >= 40:
                    break
                count += 1
                total += h
                if not broke and h == 0:
                    streak += 1
                elif h != 0:
                    broke = True
            avg = (total / count) if count else 0.0
            if count >= 5 and avg <= 5.0:
                streak = max(streak, 3)
        except sqlite3.Error:
            pass
        if restarted_at <= 0:
            ctx["zero_streak"][tvid] = streak
        elif count == 0:
            # Recently restarted from observation: ignore pre-restart zero-haul history until raided again.
            return False
    return streak >= 3


def classify_rows(
    lists: list[dict],
    slots: list[dict],
    kinds: dict[str, str],
    rules_state: dict,
    ctx: dict,
    db_path,
    server: str,
) -> list[dict]:
    """Return one decision per row that needs managing (inactive rows and rows to delete)."""
    info = {int(fl["id"]): fl for fl in lists or [] if fl.get("id") is not None}
    names = {lid: str(fl.get("name") or "").strip() for lid, fl in info.items()}
    obs_lists = {lid for lid, n in names.items() if is_observation_list(n)}
    cranny_lists = {lid for lid, n in names.items() if is_cranny_list(n)}
    from travian.modules.farm_rules import is_standby_farm_list, is_oasis_list as _canonical_is_oasis_list

    standby_names = {
        lid for lid, n in names.items()
        if is_standby_farm_list(n) and lid not in obs_lists and lid not in cranny_lists
    }

    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if _int(sl.get("list_id")) is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)

    def is_oasis_list(lid: int) -> bool:
        if lid in obs_lists or lid in cranny_lists or lid in standby_names:
            return False
        if kinds.get(str(lid)) == "oasis":
            return True
        rows = rows_by_lid.get(lid, [])
        if _canonical_is_oasis_list(info.get(lid), rows):
            return True
        oasis_like = sum(1 for r in rows if _target_kind(r) in ("oasis", "occupied_oasis"))
        return bool(rows) and oasis_like * 2 > len(rows)

    # duplicates: same coordinate on several non-oasis, non-holding lists
    by_xy: dict[tuple[int, int], list[dict]] = {}
    for sl in slots or []:
        lid = _int(sl.get("list_id"))
        if lid is None or lid in obs_lists or lid in cranny_lists or is_oasis_list(lid) or sl.get("x") is None:
            continue
        by_xy.setdefault((int(sl["x"]), int(sl["y"])), []).append(sl)

    from travian.modules.observation_scout import (
        is_cranny_blocked,
        is_demolished_zero_defense,
        is_residence_demolished,
    )

    demolished_vids = ctx.get("demolished_vids") or set()

    def _is_demolished_res(tg: dict | None) -> bool:
        return is_residence_demolished(tg, demolished_vids=demolished_vids)

    # Coordinates already active on any non-observation, non-oasis list, plus observation rows
    # leaving observation (so the matching original row is kept instead of bounced back).
    active_non_obs_xy: set[tuple[int, int]] = set()
    active_non_cranny_by_xy: dict[tuple[int, int], dict] = {}
    cranny_coords: set[tuple[int, int]] = set()
    obs_coords: set[tuple[int, int, int]] = set()
    obs_restart_coords: set[tuple[int, int, int]] = set()
    for sl in slots or []:
        lid = _int(sl.get("list_id"))
        if lid is None or sl.get("x") is None or sl.get("y") is None:
            continue
        xy = (int(sl["x"]), int(sl["y"]))
        if lid in cranny_lists:
            cranny_coords.add(xy)
        elif lid in obs_lists:
            svid = _int((info.get(lid) or {}).get("village_id"))
            if svid is not None:
                obs_coords.add((svid, xy[0], xy[1]))
                _obs_tg = _target_for_slot(ctx, sl)
                _obs_reason = str((_obs_tg or {}).get("fail_reason") or "")
                if _obs_tg is not None and not _is_cranny_exceeded(_obs_tg, ctx)[0] and (
                    _obs_reason.startswith("observation_restart_ready")
                    or _is_demolished_res(_obs_tg)
                ):
                    obs_restart_coords.add((svid, xy[0], xy[1]))
        elif not is_oasis_list(lid) and bool(sl.get("active")):
            active_non_obs_xy.add(xy)
            active_non_cranny_by_xy.setdefault(xy, sl)

    decisions: list[dict] = []
    closed = (rules_state or {}).get("closed") or {}
    admission = admission_from_context(ctx)
    for sl in slots or []:
        lid = _int(sl.get("list_id"))
        sid = sl.get("slot_id")
        if lid is None or sid is None or sl.get("x") is None or sl.get("y") is None:
            continue
        active = bool(sl.get("active"))
        oasis_list = is_oasis_list(lid)
        tvid = _int(sl.get("target_id"), 0) or 0
        owner = ctx["owners"].get(tvid) if tvid else None
        kind = _target_kind(sl)
        d = {
            "list_id": lid, "slot_id": sid, "list_name": names.get(lid, str(lid)),
            "source_village_id": _int((info.get(lid) or {}).get("village_id")),
            "source_village": str((info.get(lid) or {}).get("village") or ""),
            "x": int(sl["x"]), "y": int(sl["y"]), "target_id": tvid,
            "active": active, "running": _int(sl.get("running"), 0), "slot": sl,
        }

        # --- deletions -------------------------------------------------------
        if oasis_list:
            if kind in ("occupied_oasis", "village"):
                decisions.append({**d, "disposition": "delete", "reason": "oasis_occupied_or_village",
                                  "detail": f"target_type={sl.get('target_type')} {sl.get('target_name') or ''}".strip()})
                continue
        else:
            verdict = admission.slot(sl, "keep" if active else "open")
            if verdict.blocked:
                decisions.append({**d, "disposition": verdict.disposition, "reason": verdict.reason,
                                  "detail": verdict.detail})
                continue

        _xy = (int(sl["x"]), int(sl["y"]))
        _tg = _target_for_slot(ctx, sl)
        if not oasis_list and lid not in cranny_lists and is_cranny_blocked(_tg):
            # Peter 2026-12-26: targets whose cranny exceeds warehouse live in the dedicated
            # 「山洞大於倉庫」 list (never raided, never catapulted), not in 「觀察」.
            decisions.append({**d, "disposition": "move_cranny", "reason": "cranny_gt_warehouse_hold",
                              "detail": f"cranny_blocked fail={str((_tg or {}).get('fail_reason') or '')[:60]}"})
            continue
        if not oasis_list and lid not in cranny_lists and lid not in obs_lists and _xy in cranny_coords:
            _peer_haul = _latest_haul(sl)
            if active and _peer_haul is not None and _peer_haul > 0 and _sword(sl) not in ("red", "yellow"):
                # The copy in 「山洞大於倉庫」 lacks an observation_cranny_gt_warehouse stamp while
                # this active formal row is yielding green loot; keep this row and let the cranny-list
                # branch delete the stale copy so the two lists never coexist.
                continue
            decisions.append({**d, "disposition": "move_cranny", "reason": "cranny_gt_warehouse_hold",
                              "detail": f"already_in_cranny_list fail={str((_tg or {}).get('fail_reason') or '-')[:60]}"})
            continue

        if active:
            continue

        # --- inactive rows ---------------------------------------------------
        if lid in cranny_lists:
            from travian.modules.observation_scout import _resources as _cr_res, lootable_above_cranny as _cr_loot
            _loot_here = _cr_loot(_cr_res(_tg)) if _tg is not None else None
            _peer = active_non_cranny_by_xy.get(_xy)
            if _peer is not None and not is_cranny_blocked(_tg):
                _peer_haul = _latest_haul(_peer)
                if _loot_here is not None and _loot_here > 0:
                    decisions.append({
                        **d,
                        "disposition": "delete",
                        "reason": "cranny_stale_hauled",
                        "detail": f"lootable={_loot_here}>0 and active on list {_peer.get('list_id')}; remove stale cranny copy",
                    })
                    continue
                if _peer_haul is not None and _peer_haul > 0 and _sword(_peer) not in ("red", "yellow"):
                    decisions.append({
                        **d,
                        "disposition": "delete",
                        "reason": "cranny_stale_hauled",
                        "detail": f"active haul={_peer_haul} on list {_peer.get('list_id')}; remove stale cranny copy",
                    })
                    continue
            if _loot_here is not None and _loot_here > 0:
                decisions.append({
                    **d,
                    "disposition": "standby",
                    "reason": "cranny_release_lootable",
                    "detail": f"lootable={_loot_here}>0 (any resource>cranny); release from cranny hold",
                })
                continue
            _detail = (
                f"cranny_blocked fail={str((_tg or {}).get('fail_reason') or '')[:60]}"
                if is_cranny_blocked(_tg)
                else f"held_in_cranny_list fail={str((_tg or {}).get('fail_reason') or '-')[:60]}"
            )
            decisions.append({**d, "disposition": "cranny_hold", "reason": "cranny_gt_warehouse_hold",
                              "detail": _detail})
            continue

        if lid in obs_lists:
            if _tg is not None and str(_tg.get("fail_reason") or "").startswith("observation_restart_ready"):
                # Periodic observation scout: cranny is not above the warehouse and residence/palace/CC
                # are gone (none, or demolished), so put the target back on a normal dead-farm list.
                decisions.append({**d, "disposition": "restore", "reason": "observation_scout_restart",
                                  "detail": f"scout decision {str(_tg.get('fail_reason'))[:60]}"})
                continue
            _cr_exc, _cr_detail = _is_cranny_exceeded(_tg, ctx)
            if _cr_exc:
                decisions.append({**d, "disposition": "move_cranny", "reason": "cranny_gt_warehouse_hold",
                                  "detail": _cr_detail})
                continue
            if (int(sl["x"]), int(sl["y"])) in active_non_obs_xy:
                # Target is already active on a normal farm list; never keep a stale observation copy.
                decisions.append({**d, "disposition": "delete", "reason": "duplicate_in_active_list",
                                  "detail": "active on another farm list"})
                continue
            if _is_demolished_res(_tg):
                _wall_now = _int((_tg or {}).get("wall_level"), 0) or 0
                _tg_vid = _int((_tg or {}).get("village_id"), 0) or 0
                if is_demolished_zero_defense(_tg):
                    decisions.append({
                        **d,
                        "disposition": "restore",
                        "reason": "observation_demolished_leave",
                        "detail": f"demolished w=0 r=0; leave observation ({str((_tg or {}).get('fail_reason') or '-')[:60]})",
                    })
                else:
                    _wtag = " catapult_wall_in_flight" if _tg_vid in (ctx.get("cata_wall_inflight") or set()) else ""
                    decisions.append({
                        **d,
                        "disposition": "restore",
                        "reason": "observation_demolished_wall",
                        "detail": f"residence demolished wall={_wall_now}{_wtag}; leave observation ({str((_tg or {}).get('fail_reason') or '-')[:60]})",
                    })
                continue
            haul_now = _latest_haul(sl)
            if haul_now is not None and haul_now > 0 and _sword(sl) not in ("red", "yellow"):
                # Latest wave brought loot: the target is productive again, so it must not sit in
                # observation. Keep the original row (or put it back) and drop the observation copy.
                decisions.append({**d, "disposition": "restore", "reason": "observation_restored_haul",
                                  "detail": f"latest haul={haul_now}; leave observation"})
                continue
            decisions.append({**d, "disposition": "observation", "reason": "zero_haul_observation", "detail": ""})
            continue
        if (
            not oasis_list
            and d["source_village_id"] is not None
            and (int(d["source_village_id"]), int(sl["x"]), int(sl["y"])) in obs_coords
        ):
            _obs_key = (int(d["source_village_id"]), int(sl["x"]), int(sl["y"]))
            if not _is_cranny_exceeded(_tg, ctx)[0] and _obs_key in obs_restart_coords:
                # The observation copy is being restored right now; keep this original row out of
                # the observation move queue so step #2 never bounces it straight back into 觀察.
                pass
            else:
                haul_now = _latest_haul(sl)
                if _is_cranny_exceeded(_tg, ctx)[0] or not (haul_now is not None and haul_now > 0 and _sword(sl) not in ("red", "yellow")):
                    decisions.append({**d, "disposition": "observation", "reason": "zero_haul_observation",
                                      "detail": "observation copy exists; remove original once running == 0"})
                    continue
            # Latest wave brought loot: the observation copy is removed by the restore step and this
            # original row goes back to the normal classification below (surplus reopen / sword logic).
        if not oasis_list:
            entries = by_xy.get((int(sl["x"]), int(sl["y"])), [])
            others = [o for o in entries if o is not sl]
            if others:
                def rank(o):
                    return (0 if o.get("active") else 1, float(o.get("distance") or 9e9))
                best = min(entries, key=rank)
                if best is not sl and (best.get("active") or rank(best) <= rank(sl)):
                    decisions.append({**d, "disposition": "delete", "reason": "duplicate_pending_delete",
                                      "detail": f"kept list {best.get('list_id')}"})
                    continue
        if not oasis_list:
            _tkey = f"{lid}:{int(sl['x'])}:{int(sl['y'])}"
            _closed_lists_map = (rules_state or {}).get("closed_lists") or {}
            _l_reason = str((_closed_lists_map.get(str(lid)) or {}).get("reason") or "")
            _r_reason = str((closed.get(_tkey) or {}).get("reason") or "")
            if _l_reason == "troop_shortage_tier" or _r_reason == "troop_shortage_tier":
                decisions.append({
                    **d,
                    "disposition": "special",
                    "reason": "troop_shortage_tier",
                    "detail": f"whole-list closed by Policy A (list={lid})",
                })
                continue
        if oasis_list:
            key = f"{lid}:{int(sl['x'])}:{int(sl['y'])}"
            rec = closed.get(key) or {}
            colour = _sword(sl)
            if colour in ("red", "yellow"):
                # Latest report is still a loss: the row stays off until it turns green again,
                # whatever closed it (sword record or troop plan).
                decisions.append({**d, "disposition": "special", "reason": "oasis_red_sword",
                                  "detail": f"latest={colour} closed={rec.get('reason') or '-'}"})
            else:
                decisions.append({**d, "disposition": "special", "reason": "oasis_troop_plan",
                                  "detail": f"closed={rec.get('reason') or '-'} latest={colour or 'none'}"})
            continue
        if lid in standby_names:
            decisions.append({**d, "disposition": "standby", "reason": "dead_farm_candidate", "detail": ""})
            continue
        colour = _sword(sl)
        if kind == "natars":
            tgt = _target_for_slot(ctx, sl) or {}
            if _zero_haul(slot=sl, ctx=ctx, db_path=db_path, server=server):
                _cr_exc, _cr_detail = _is_cranny_exceeded(tgt, ctx)
                if _cr_exc:
                    decisions.append({**d, "disposition": "move_cranny", "reason": "cranny_gt_warehouse_hold",
                                      "detail": _cr_detail})
                    continue
                if is_demolished_zero_defense(tgt):
                    decisions.append({
                        **d,
                        "disposition": "special",
                        "reason": "demolished_zero_haul_cooldown",
                        "detail": f"last_haul={sl.get('last_raid_haul')} fail={tgt.get('fail_reason') or '-'}",
                    })
                    continue
                if _is_demolished_res(tgt):
                    _wall_now = _int(tgt.get("wall_level"), 0) or 0
                    _tg_vid = _int(tgt.get("village_id"), 0) or 0
                    _wtag = " catapult_wall_in_flight" if _tg_vid in (ctx.get("cata_wall_inflight") or set()) else ""
                    decisions.append({
                        **d,
                        "disposition": "special",
                        "reason": "demolished_wall_pending",
                        "detail": f"residence demolished wall={_wall_now}{_wtag} last_haul={sl.get('last_raid_haul')} fail={tgt.get('fail_reason') or '-'}",
                    })
                    continue
                decisions.append({**d, "disposition": "observation", "reason": "zero_haul_observation",
                                  "detail": f"last_haul={sl.get('last_raid_haul')} fail={tgt.get('fail_reason') or '-'}"})
                continue
            if colour in ("red", "yellow"):
                decisions.append({**d, "disposition": "special", "reason": "sword_pending_clear",
                                  "detail": f"latest={colour} state={tgt.get('state') or '-'}"
                                            + (" catapult_in_flight" if tvid in ctx["cata_inflight"] else "")})
            else:
                # Latest report is green (or none): the old sword no longer describes the target, so the
                # row is back under the normal surplus reopen logic of manual_farm_optimizer.
                decisions.append({**d, "disposition": "special", "reason": "green_awaiting_surplus_reopen",
                                  "detail": f"latest={colour or 'none'} last_haul={sl.get('last_raid_haul')} "
                                            f"troops={{{', '.join(f'{k}:{v}' for k, v in sorted((sl.get('troops') or {}).items()) if v)}}}"})
            continue
        troops = {k: _int(v, 0) or 0 for k, v in (sl.get("troops") or {}).items() if (_int(v, 0) or 0) > 0}
        if troops and set(troops) == {"t10"}:
            # Settler-only placeholder row (e.g. "next target" t10=1): intentionally kept off.
            decisions.append({**d, "disposition": "special", "reason": "settler_placeholder",
                              "detail": "t10 settler-only row"})
            continue
        if kind == "village":
            decisions.append({**d, "disposition": "standby", "reason": "dead_farm_candidate",
                              "detail": f"{(owner or {}).get('player_name') or ''} latest={colour or 'none'}"})
            continue
        decisions.append({**d, "disposition": "special", "reason": "unclassified_inactive", "detail": f"kind={kind}"})
    return decisions



LINGER_REASONS = {
    "demolished_zero_haul_cooldown",
    "demolished_wall_pending",
    "sword_pending_clear",
    "green_awaiting_surplus_reopen",
    "dead_farm_candidate",
    "unclassified_inactive",
}


def _latest_raid_full(db_path, server: str, tvid: int) -> bool:
    if not tvid:
        return False
    try:
        with _conn(db_path) as conn:
            row = conn.execute(
                "SELECT haul_total, carry_capacity FROM raid_history WHERE server = ? AND village_id = ? "
                "ORDER BY raided_at DESC LIMIT 1",
                (server, int(tvid)),
            ).fetchone()
    except sqlite3.Error:
        return False
    if not row:
        return False
    haul, cap = int(row[0] or 0), int(row[1] or 0)
    return cap > 0 and haul >= cap


def _lootable_of(tgt: dict | None) -> int:
    if not tgt:
        return 0
    raw = tgt.get("resources_json") or tgt.get("resources") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return 0
    if raw.get("lootable") is not None:
        try:
            return max(0, int(raw.get("lootable") or 0))
        except (TypeError, ValueError):
            return 0
    try:
        cranny = max(0, int(raw.get("cranny") or 0))
        vals = [max(0, int(raw.get(k) or 0)) for k in ("wood", "clay", "iron", "crop")]
        if any(v > 0 for v in vals):
            return sum(max(0, v - cranny) for v in vals)
        return max(0, int(raw.get("total") or 0) - cranny * 4)
    except (TypeError, ValueError):
        return 0


def _latest_green_haul(db_path, server: str, tvid: int, slot: dict | None = None) -> int:
    if slot:
        h = _latest_haul(slot)
        if h is not None and h > 0 and _sword(slot) not in ("red", "yellow"):
            return int(h)
    if not tvid:
        return 0
    try:
        with _conn(db_path) as conn:
            row = conn.execute(
                "SELECT haul_total, sword_color FROM raid_history WHERE server = ? AND village_id = ? "
                "ORDER BY raided_at DESC LIMIT 1",
                (server, int(tvid)),
            ).fetchone()
    except sqlite3.Error:
        return 0
    if not row:
        return 0
    sword = str(row[1] or "").strip().lower()
    if sword in ("red", "yellow"):
        return 0
    return max(0, int(row[0] or 0))


def resolve_lingering_inactive(
    decisions: list[dict],
    lists: list[dict],
    kinds: dict[str, str],
    ctx: dict,
    db_path,
    server: str,
) -> list[dict]:
    """Disabled rows must not linger inside active non-oasis farm lists.

    A proven full-bag row (latest raid filled its carry, lootable > 0) is reopened so it keeps
    raiding. Every other disabled row on an active list is moved to that village's
    auto-dead-waiting holding list (duplicates are still deleted by the duplicate rule).
    Holding lists (觀察, 山洞大於倉庫, auto-dead-waiting/pending/failed), oasis lists and the
    settler placeholder are left alone.
    """
    names = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in lists or [] if fl.get("id") is not None}
    out = []
    admission = admission_from_context(ctx)
    for d in decisions:
        name = str(d.get("list_name") or "").strip()
        low = name.lower()
        lid = int(d["list_id"])
        holding = is_holding_list(name) or low.startswith("auto-dead-") and any(m in low for m in ("waiting", "pending", "failed"))
        oasis = (kinds or {}).get(str(lid)) == "oasis" or any(tok in low for tok in ("oasis", "wood-crop", "brick-iron", "brick-icon", "綠洲"))
        if not oasis and not d.get("active") and d.get("reason") in LINGER_REASONS:
            verdict = admission.decide(d.get("x"), d.get("y"), d.get("target_id"),
                                       name=(d.get("slot") or {}).get("target_name") or "", operation="open")
            if verdict.blocked:
                out.append({**d, "disposition": verdict.disposition, "reason": verdict.reason,
                            "detail": verdict.detail})
                continue
        if (
            d.get("active")
            or holding
            or oasis
            or d.get("reason") not in LINGER_REASONS
            or low == "next target"
        ):
            out.append(d)
            continue
        slot = dict(d.get("slot") or {})
        slot.setdefault("x", d.get("x"))
        slot.setdefault("y", d.get("y"))
        if d.get("target_id"):
            slot.setdefault("target_id", d.get("target_id"))
        tgt = _target_for_slot(ctx, slot)
        tvid = _int(d.get("target_id"), 0) or 0
        if not tvid and tgt is not None:
            for vid, row in (ctx.get("targets") or {}).items():
                if row is tgt:
                    tvid = int(vid)
                    break
        colour = _sword(slot)
        _ready_demolished = (
            tgt is not None
            and str(tgt.get("state") or "") == "scouted_ready"
            and not bool(tgt.get("has_defenders"))
            and not str(tgt.get("fail_reason") or "").startswith("zero_haul_cranny")
            and is_residence_demolished(tgt, demolished_vids=(ctx or {}).get('cata_demolished'))
        )
        _loot_now = _lootable_of(tgt)
        _green_haul_now = _latest_green_haul(db_path, server, tvid, slot)
        _has_loot_proof = _loot_now > 0 or _green_haul_now > 0
        if (
            colour not in ("red", "yellow")
            and _has_loot_proof
            and (_latest_raid_full(db_path, server, tvid) or _ready_demolished)
        ):
            _reopen_reason = "full_bag_reopen" if _latest_raid_full(db_path, server, tvid) else "demolished_ready_reopen"
            out.append({**d, "disposition": "reopen", "reason": _reopen_reason,
                        "detail": f"lootable={_loot_now} last_green_haul={_green_haul_now}; was {d.get('reason')}"})
            continue
        _run_cnt = _int(d.get("running"), 0) or 0
        _mv_prefix = (
            f"pending move to auto-dead-waiting (running={_run_cnt})"
            if _run_cnt > 0
            else "lingering disabled row queued for auto-dead-waiting"
        )
        out.append({**d, "disposition": "move_waiting", "reason": d.get("reason"),
                    "detail": f"{_mv_prefix}; {d.get('detail') or ''}"})
    return out

def save_reasons(db_path, server: str, decisions: list[dict], now: float) -> None:
    server = server.rstrip("/")
    with _conn(db_path) as conn:
        keep = set()
        for d in decisions:
            keep.add((int(d["list_id"]), int(d["slot_id"])))
            conn.execute(
                """
                INSERT INTO farm_row_disposition (server, list_id, slot_id, list_name, source_village_id, source_village,
                    x, y, target_id, active, running, disposition, reason, detail, first_seen, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server, list_id, slot_id) DO UPDATE SET
                    list_name=excluded.list_name, source_village_id=excluded.source_village_id,
                    source_village=excluded.source_village, x=excluded.x, y=excluded.y, target_id=excluded.target_id,
                    active=excluded.active, running=excluded.running, disposition=excluded.disposition,
                    reason=excluded.reason, detail=excluded.detail, updated_at=excluded.updated_at
                """,
                (server, int(d["list_id"]), int(d["slot_id"]), d["list_name"], d["source_village_id"], d["source_village"],
                 d["x"], d["y"], d["target_id"], int(bool(d["active"])), d["running"], d["disposition"], d["reason"],
                 d.get("detail") or "", now, now),
            )
        for r in conn.execute("SELECT list_id, slot_id FROM farm_row_disposition WHERE server = ?", (server,)).fetchall():
            if (int(r[0]), int(r[1])) not in keep:
                conn.execute(
                    "DELETE FROM farm_row_disposition WHERE server = ? AND list_id = ? AND slot_id = ?",
                    (server, int(r[0]), int(r[1])),
                )


# ------------------------------------------------------------------ UI helpers


def _read_lists(page) -> tuple[list[dict], list[dict]]:
    from travian.modules.farm_list import fill_missing_rows, list_farm_lists, open_farm_lists
    from travian.modules.patrol import red_sword_slots

    open_farm_lists(page, fresh=True)
    lists = list_farm_lists(page)
    slots = fill_missing_rows(page, lists, red_sword_slots(page))
    return lists, slots


@_scheduled_ui_operation
def _create_named_farm_list(page, village_id: int, list_name: str) -> bool:
    """Create a farm list with the given name on one village, with onlyLosses enabled."""
    from travian.automations.dead_farm import _dismiss_open_dialogs
    from travian.modules.patrol import _click_locator, _set_input

    _dismiss_open_dialogs(page)
    btn = page.locator("button.createFarmList")
    if btn.count() == 0 or not _click_locator(btn.first):
        return False
    page.wait_for_timeout(600)
    dlg = page.locator(".dialogWrapper, .dialogV2, .dialog").first
    name_inp = dlg.locator('input[name="listName"]')
    vid_sel = dlg.locator('select[name="villageId"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    if name_inp.count() == 0 or vid_sel.count() == 0 or save_btn.count() == 0:
        page.keyboard.press("Escape")
        return False
    _set_input(name_inp.first, str(list_name))
    vid_sel.first.select_option(str(int(village_id)))
    only_losses = dlg.locator('input[name="onlyLosses"]')
    if only_losses.count() > 0:
        try:
            if not only_losses.first.is_checked():
                only_losses.first.check(force=True)
        except Exception:
            pass
    if not _click_locator(save_btn.first):
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(900)
    return True


def _create_observation_list(page, village_id: int) -> bool:
    """Create a farm list named 觀察 for one source village, with onlyLosses enabled."""
    return _create_named_farm_list(page, village_id, OBSERVATION_LIST_NAME)


def _create_cranny_list(page, village_id: int) -> bool:
    """Create the single dedicated farm list named 山洞大於倉庫, with onlyLosses enabled."""
    return _create_named_farm_list(page, village_id, CRANNY_LIST_NAME)


@_scheduled_ui_operation
@_multi_add_troop_gateway
def _add_row(page, list_id: int, x: int, y: int, troops: dict) -> bool:
    """Add (x|y) to a list. The new row is switched off right away (Travian adds rows active)."""
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("add"):
        return False
    from travian.automations.dead_farm import _dismiss_open_dialogs
    from travian.modules.farm_list import _ensure_farm_list_expanded, _farm_list_wrapper, deactivate_slot
    from travian.modules.patrol import _click_locator, _set_input
    from travian.modules.target_admission import write_decision

    if write_decision(page, x, y, operation="add", list_id=list_id).blocked:
        return False
    _dismiss_open_dialogs(page)
    _ensure_farm_list_expanded(page, int(list_id))
    wrapper = _farm_list_wrapper(page, int(list_id))
    add_btn = wrapper.locator("td.addTarget")
    if add_btn.count() == 0 or not _click_locator(add_btn.first):
        return False
    page.wait_for_timeout(600)
    dlg = page.locator(".dialogWrapper, .dialogV2, .dialog").first
    list_sel = dlg.locator('select[name="listId"]')
    x_inp = dlg.locator('input[name="x"]')
    y_inp = dlg.locator('input[name="y"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    if x_inp.count() == 0 or y_inp.count() == 0 or save_btn.count() == 0:
        page.keyboard.press("Escape")
        return False
    if list_sel.count() > 0:
        list_sel.first.select_option(str(int(list_id)))
    _set_input(x_inp.first, str(int(x)))
    _set_input(y_inp.first, str(int(y)))
    units = {k: int(v) for k, v in (troops or {}).items() if _int(v, 0)}
    if not units:
        page.keyboard.press("Escape")
        return False
    for key, count in units.items():
        inp = dlg.locator(f'input[name="{key}"]')
        if inp.count() == 0:
            page.keyboard.press("Escape")
            return False
        _set_input(inp.first, str(int(count)))
    if not _click_locator(save_btn.first):
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(800)
    _dismiss_open_dialogs(page)
    def _find_added():
        _, cur_slots = _read_lists(page)
        for sl in cur_slots:
            if _int(sl.get("list_id")) == int(list_id) and _int(sl.get("x")) == int(x) and _int(sl.get("y")) == int(y):
                return sl
        return None

    added = _find_added()
    if added is None:
        return False
    if added.get("active") and added.get("slot_id") is not None:
        for _ in range(2):
            ok = deactivate_slot(page, int(list_id), added["slot_id"])
            check = _find_added()
            if check is None:
                return False
            if not check.get("active"):
                return True
            added = check
            if not ok:
                page.wait_for_timeout(400)
        print(
            f"farm disposition add_row failed to deactivate list={list_id} ({x}|{y}) slot={added.get('slot_id')}",
            flush=True,
        )
        return False
    return True


@_scheduled_ui_operation
def _ensure_off(page, lid: int, sid) -> bool:
    from travian.modules.farm_list import deactivate_slot, open_farm_lists

    res = deactivate_slot(page, int(lid), sid)
    if not res:
        open_farm_lists(page, fresh=True)
        res = deactivate_slot(page, int(lid), sid)
    return bool(res)


@_scheduled_ui_operation
def _delete(page, lid: int, sid) -> bool:
    from travian.automations.dead_farm import _delete_slot_ui
    from travian.modules.farm_list import open_farm_lists

    def still_present() -> bool:
        # The UI helper reports success when the row leaves the DOM, but long lists only draw
        # rows scrolled into view, so confirm against the page data of a freshly loaded page.
        _, slots_now = _read_lists(page)
        return any(_int(s.get("list_id")) == int(lid) and str(s.get("slot_id")) == str(sid) for s in slots_now)

    ok = _delete_slot_ui(page, int(lid), sid)
    if ok and not still_present():
        return True
    open_farm_lists(page, fresh=True)
    if not still_present():
        return True
    ok = _delete_slot_ui(page, int(lid), sid)
    return bool(ok) and not still_present()


def _label(d: dict) -> str:
    return f"{d['list_name']}@{d.get('source_village') or d.get('source_village_id')} {d['x']}|{d['y']}"


# ------------------------------------------------------------------ main pass

_LAST_RUN = {"at": 0.0}


def run_disposition(page, slots: list[dict], lists: list[dict], kinds: dict[str, str], rules_state: dict,
                    *, now: float | None = None, max_actions: int = 14, min_interval: float = 45.0,
                    dry_run: bool = False) -> dict[str, Any]:
    from travian.config import SERVER
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH
    from travian.store import load as _store_load

    now = time.time() if now is None else float(now)
    summary: dict[str, Any] = {"deleted": [], "deactivated": [], "moved": [], "created_lists": [], "errors": [],
                               "reasons": {}}
    if now - _LAST_RUN["at"] < min_interval:
        summary["skipped"] = "interval"
        return summary
    _LAST_RUN["at"] = now
    server = str(SERVER).rstrip("/")
    db_path = DEFAULT_DB_PATH
    own_vids: set[int] = set()
    try:
        cfg = _store_load() or {}
        patrol = (((cfg.get("automations") or {}).get("farm_list") or {}).get("patrol") or {})
        own_vids = {int(k) for k in (patrol.get("villages") or {}) if str(k).isdigit()}
    except Exception:
        pass
    own_vids |= {_int(fl.get("village_id")) for fl in lists or [] if fl.get("village_id") is not None}
    ctx = load_context(db_path, server, own_vids)
    decisions = classify_rows(lists, slots, kinds, rules_state, ctx, db_path, server)
    # Villages switched off by farm.disabled_villages are left exactly as they are: no delete,
    # move, restore or deactivate from disposition (rows are only switched off by the check lane).
    from travian.modules.farm_rules import disabled_farm_list_ids
    _disabled_lists = disabled_farm_list_ids(lists)
    _obs_exit_reasons = {
        "observation_demolished_leave",
        "observation_demolished_wall",
        "observation_scout_restart",
        "observation_restored_haul",
        "duplicate_in_active_list",
    }
    if _disabled_lists:
        decisions = [
            d for d in decisions
            if str(d.get("list_id")) not in _disabled_lists
            or (
                is_observation_list(d.get("list_name"))
                and d.get("reason") in _obs_exit_reasons
            )
        ]
    decisions = resolve_lingering_inactive(decisions, lists, kinds, ctx, db_path, server)
    for d in decisions:
        summary["reasons"][d["reason"]] = summary["reasons"].get(d["reason"], 0) + 1
    save_reasons(db_path, server, decisions, now)
    if dry_run or page is None:
        summary["decisions"] = decisions
        return summary

    actions = 0
    mutated = False

    def find_slot(cur_slots, lid, sid):
        for s in cur_slots:
            if _int(s.get("list_id")) == int(lid) and str(s.get("slot_id")) == str(sid):
                return s
        return None

    # 1. deletions (living players, ASI, occupied oases, duplicates)
    for d in [d for d in decisions if d["disposition"] == "delete"]:
        if actions >= max_actions:
            break
        sl = d["slot"]
        try:
            if d["active"]:
                if _ensure_off(page, d["list_id"], d["slot_id"]):
                    summary["deactivated"].append(f"{_label(d)} ({d['reason']})")
                    actions += 1
                    mutated = True
                    print(f"farm disposition deactivated {_label(d)} reason={d['reason']}", flush=True)
                else:
                    summary["errors"].append(f"deactivate:{_label(d)}")
                continue
            # Deleting any slot while waves are in flight drops the list's onlyLosses
            # suppression, and the returning green raids then appear as reports.
            # Inactive duplicates stay until those waves land, then they are deleted.
            # Peter 2026-12-30: the game allows deleting rows whose troops are in transit.
            if _delete(page, d["list_id"], d["slot_id"]):
                summary["deleted"].append(f"{_label(d)} ({d['reason']})")
                actions += 1
                mutated = True
                print(f"farm disposition deleted {_label(d)} reason={d['reason']} {d.get('detail') or ''}", flush=True)
            else:
                summary["errors"].append(f"delete:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"{_label(d)}:{type(exc).__name__}")

    # 1b. observation rows whose latest wave brought loot leave observation: keep the original row
    # (back under normal reopen logic) or, if the original is already gone, put it back on a raiding
    # list of the same source village; then delete the observation copy. Result: exactly one row.
    restores = [d for d in decisions if d["disposition"] == "restore"]
    restored_xy: set[tuple[int | None, int, int]] = set()
    if restores:
        cur_lists, cur_slots = _read_lists(page)
    for d in restores:
        if actions >= max_actions:
            break
        svid = d["source_village_id"]
        try:
            obs_row = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if obs_row is None:
                continue
            names_now = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in cur_lists if fl.get("id") is not None}
            vid_now = {int(fl["id"]): _int(fl.get("village_id")) for fl in cur_lists if fl.get("id") is not None}

            def _same_target(sl):
                return _int(sl.get("x")) == d["x"] and _int(sl.get("y")) == d["y"]

            originals = [sl for sl in cur_slots
                         if _same_target(sl) and _int(sl.get("list_id")) in vid_now
                         and not is_holding_list(names_now.get(_int(sl.get("list_id")), ""))
                         and vid_now.get(_int(sl.get("list_id"))) == svid
                         and not names_now.get(_int(sl.get("list_id")), "").lower().startswith("auto-dead-")]
            if not originals:
                cands = [sl for sl in cur_slots
                         if _same_target(sl) and _int(sl.get("list_id")) in vid_now
                         and not is_holding_list(names_now.get(_int(sl.get("list_id")), ""))
                         and vid_now.get(_int(sl.get("list_id"))) == svid]
                originals = cands
            _src_disabled = str(d.get("list_id")) in _disabled_lists
            if _src_disabled and not originals:
                # Disabled village (e.g. 00-1C): never add a replacement row to its raiding lists.
                # Delete the stale 觀察 copy once running == 0 so dead_farm manages the target on
                # an enabled village.
                obs_row = find_slot(cur_slots, d["list_id"], d["slot_id"])
                if obs_row is None or running_attacks(obs_row):
                    continue
                if _delete(page, d["list_id"], d["slot_id"]):
                    summary["deleted"].append(f"{_label(d)} ({d['reason']}:disabled_obs_exit)")
                    actions += 1
                    mutated = True
                    print(
                        f"farm disposition exited disabled observation {_label(d)} from 觀察#{d['list_id']} "
                        f"reason={d.get('reason')} {d.get('detail') or ''}",
                        flush=True,
                    )
                    cur_lists, cur_slots = _read_lists(page)
                else:
                    summary["errors"].append(f"restore_delete_disabled_obs:{_label(d)}")
                continue
            if not originals:
                dest = [lid for lid, n in names_now.items()
                        if vid_now.get(lid) == svid and not is_holding_list(n)
                        and n.lower().startswith("dead")]
                if not dest:
                    dest = [lid for lid, n in names_now.items()
                            if vid_now.get(lid) == svid and not is_holding_list(n)
                            and not n.lower().startswith("auto-dead-")
                            and not any(tok in n.lower() for tok in ("oasis", "wood-crop", "brick", "scout"))]
                if not dest:
                    summary["errors"].append(f"restore_no_list:{_label(d)}")
                    continue
                dest_id = max(dest, key=lambda lid: sum(1 for sl in cur_slots if _int(sl.get("list_id")) == lid))
                if not _add_row(page, dest_id, d["x"], d["y"], (d["slot"].get("troops") or {})):
                    summary["errors"].append(f"restore_add:{_label(d)}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                originals = [sl for sl in cur_slots if _same_target(sl) and _int(sl.get("list_id")) == dest_id]
                if not originals:
                    summary["errors"].append(f"restore_unverified:{_label(d)}")
                    continue
                mutated = True
            obs_row = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if obs_row is None:
                continue
            if running_attacks(obs_row):
                continue
            if _delete(page, d["list_id"], d["slot_id"]):
                restored_xy.add((d["source_village_id"], d["x"], d["y"]))
                _rm_tag = {
                    "observation_scout_restart": "scout restart",
                    "observation_demolished_leave": "demolished leave",
                    "observation_demolished_wall": "demolished wall pending",
                }.get(str(d.get("reason") or ""), "latest haul>0")
                summary["moved"].append(f"{_label(d)} 觀察#{d['list_id']} -> {originals[0].get('list_id')} ({_rm_tag})")
                actions += 1
                mutated = True
                print(f"farm disposition restored {_label(d)} from 觀察#{d['list_id']} reason={d.get('reason')} "
                      f"{d.get('detail') or ''}", flush=True)
                if d.get("reason") == "observation_scout_restart":
                    # Consume the scout decision so a later return to observation needs a fresh scout.
                    try:
                        with _conn(db_path) as conn:
                            conn.execute(
                                "UPDATE dead_farm_targets SET fail_reason = ? WHERE server = ? AND x = ? AND y = ? "
                                "AND fail_reason LIKE 'observation_restart_ready%'",
                                (f"observation_restarted:{time.time():.0f}", server, int(d["x"]), int(d["y"])),
                            )
                    except sqlite3.Error as exc:
                        summary["errors"].append(f"restore_clear_marker:{_label(d)}:{exc}"[:200])
                cur_lists, cur_slots = _read_lists(page)
            else:
                summary["errors"].append(f"restore_delete_observation:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"restore:{_label(d)}:{type(exc).__name__}:{exc}"[:200])

    # 1c. cranny > warehouse moves -> single dedicated 「山洞大於倉庫」 list (never raided/catapulted)
    cranny_moves = [
        d for d in decisions
        if d["disposition"] == "move_cranny"
        and not is_cranny_list(d["list_name"])
    ]
    cur_lists, cur_slots = (lists, slots)
    if cranny_moves and mutated:
        cur_lists, cur_slots = _read_lists(page)
    for d in cranny_moves:
        if actions >= max_actions:
            break
        try:
            cranny_fl = next(
                (fl for fl in cur_lists if is_cranny_list(fl.get("name"))
                 and _int(fl.get("village_id")) == CRANNY_LIST_OWNER_VILLAGE_ID),
                None,
            ) or next((fl for fl in cur_lists if is_cranny_list(fl.get("name"))), None)
            if cranny_fl is None:
                enabled_vids = [
                    _int(fl.get("village_id"))
                    for fl in cur_lists
                    if fl.get("id") is not None and str(fl["id"]) not in _disabled_lists
                    and _int(fl.get("village_id")) is not None
                ]
                owner_vid = (
                    CRANNY_LIST_OWNER_VILLAGE_ID
                    if CRANNY_LIST_OWNER_VILLAGE_ID in enabled_vids
                    else (enabled_vids[0] if enabled_vids else None)
                )
                if owner_vid is None or not _create_cranny_list(page, int(owner_vid)):
                    summary["errors"].append(f"create_cranny_list:{owner_vid}")
                    break
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                cranny_fl = next((fl for fl in cur_lists if is_cranny_list(fl.get("name"))), None)
                if cranny_fl is None:
                    summary["errors"].append("cranny_list_missing_after_create")
                    break
                summary["created_lists"].append(f"{CRANNY_LIST_NAME}@{owner_vid} id={cranny_fl['id']}")
                print(f"farm disposition created cranny list {CRANNY_LIST_NAME}@{owner_vid} id={cranny_fl['id']}", flush=True)
            cranny_id = int(cranny_fl["id"])
            if cranny_fl.get("only_losses") is False:
                from travian.automations.dead_farm import _enable_only_losses_on_managed_list_ui
                _enable_only_losses_on_managed_list_ui(page, cranny_id, CRANNY_LIST_NAME, managed_only=False)
            present = [s for s in cur_slots if _int(s.get("list_id")) == cranny_id
                       and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                if not _add_row(page, cranny_id, d["x"], d["y"], dict((d.get("slot") or {}).get("troops") or {})):
                    summary["errors"].append(f"add_cranny:{_label(d)}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                present = [s for s in cur_slots if _int(s.get("list_id")) == cranny_id
                           and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                summary["errors"].append(f"cranny_row_unverified:{_label(d)}")
                continue
            if present[0].get("active"):
                _ensure_off(page, cranny_id, present[0]["slot_id"])
                mutated = True
            _mc_tgt = _target_for_slot(ctx, d["slot"])
            if _mc_tgt is not None:
                from travian.modules.observation_scout import (
                    OBS_CRANNY, OBSERVATION_CRANNY_INTERVAL_HOURS, is_cranny_blocked as _mc_is_cb,
                )
                if not _mc_is_cb(_mc_tgt):
                    _ref_ts = float(_mc_tgt.get("last_scout_at") or now)
                    _mark_reason = f"{OBS_CRANNY}:{_ref_ts:.0f}"
                    _cd_until = now + float(OBSERVATION_CRANNY_INTERVAL_HOURS) * 3600.0
                    try:
                        with _conn(db_path) as conn:
                            conn.execute(
                                "UPDATE dead_farm_targets SET state = 'scout_failed_inactive', "
                                "fail_reason = ?, next_scout_after = MAX(COALESCE(next_scout_after, 0), ?), "
                                "slot_active = 0, updated_at = ? WHERE server = ? AND village_id = ?",
                                (_mark_reason, _cd_until, now, server, int(_mc_tgt["village_id"])),
                            )
                        _mc_tgt["state"] = "scout_failed_inactive"
                        _mc_tgt["fail_reason"] = _mark_reason
                    except sqlite3.Error as exc:
                        summary["errors"].append(f"cranny_mark_target:{_label(d)}:{exc}"[:200])
            orig = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if orig is None:
                continue
            if orig.get("active"):
                _ensure_off(page, d["list_id"], d["slot_id"])
                continue
            if running_attacks(orig):
                continue
            if _delete(page, d["list_id"], d["slot_id"]):
                summary["moved"].append(f"{_label(d)} -> {CRANNY_LIST_NAME}#{cranny_id}")
                actions += 1
                mutated = True
                print(f"farm disposition moved {_label(d)} -> {CRANNY_LIST_NAME}#{cranny_id} reason=cranny_gt_warehouse_hold", flush=True)
                cur_slots = [s for s in cur_slots if not (_int(s.get("list_id")) == d["list_id"]
                                                          and str(s.get("slot_id")) == str(d["slot_id"]))]
            else:
                summary["errors"].append(f"delete_original:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"move_cranny:{_label(d)}:{type(exc).__name__}:{exc}"[:200])

    # 2. observation moves: Natars zero-haul rows -> 觀察 of the same source village
    moves = [
        d for d in decisions
        if d["disposition"] == "observation"
        and not is_holding_list(d["list_name"])
        and (d["source_village_id"], d["x"], d["y"]) not in restored_xy
    ]
    if moves and mutated:
        cur_lists, cur_slots = _read_lists(page)
    for d in moves:
        if actions >= max_actions:
            break
        svid = d["source_village_id"]
        if svid is None:
            summary["errors"].append(f"no_source_village:{_label(d)}")
            continue
        try:
            obs = next((fl for fl in cur_lists if is_observation_list(fl.get("name"))
                        and _int(fl.get("village_id")) == int(svid)), None)
            if obs is None:
                if not _create_observation_list(page, int(svid)):
                    summary["errors"].append(f"create_observation:{d.get('source_village')}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                obs = next((fl for fl in cur_lists if is_observation_list(fl.get("name"))
                            and _int(fl.get("village_id")) == int(svid)), None)
                if obs is None:
                    summary["errors"].append(f"observation_missing_after_create:{d.get('source_village')}")
                    continue
                summary["created_lists"].append(f"觀察@{d.get('source_village')} id={obs['id']}")
                print(f"farm disposition created observation list 觀察@{d.get('source_village')} id={obs['id']}", flush=True)
                if not obs.get("only_losses", True):
                    pass
            obs_id = int(obs["id"])
            if obs.get("only_losses") is False:
                from travian.automations.dead_farm import _enable_only_losses_on_managed_list_ui
                _enable_only_losses_on_managed_list_ui(page, obs_id, OBSERVATION_LIST_NAME, managed_only=False)
            present = [s for s in cur_slots if _int(s.get("list_id")) == obs_id
                       and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                if not _add_row(page, obs_id, d["x"], d["y"], (d["slot"].get("troops") or {})):
                    summary["errors"].append(f"add_observation:{_label(d)}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                present = [s for s in cur_slots if _int(s.get("list_id")) == obs_id
                           and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                summary["errors"].append(f"observation_row_unverified:{_label(d)}")
                continue
            if present[0].get("active"):
                _ensure_off(page, obs_id, present[0]["slot_id"])
                mutated = True
            # observation row verified: now remove the original row once nothing is in flight
            orig = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if orig is None:
                continue
            if orig.get("active"):
                _ensure_off(page, d["list_id"], d["slot_id"])
                continue
            if running_attacks(orig):
                continue
            if _delete(page, d["list_id"], d["slot_id"]):
                summary["moved"].append(f"{_label(d)} -> 觀察#{obs_id}")
                actions += 1
                mutated = True
                print(f"farm disposition moved {_label(d)} -> 觀察#{obs_id} reason=zero_haul_observation", flush=True)
                cur_slots = [s for s in cur_slots if not (_int(s.get("list_id")) == d["list_id"]
                                                          and str(s.get("slot_id")) == str(d["slot_id"]))]
            else:
                summary["errors"].append(f"delete_original:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"move:{_label(d)}:{type(exc).__name__}:{exc}"[:200])

    # 3. dead-farm candidates or released lootable cranny rows -> standby list of the same village
    cands = [d for d in decisions if d["disposition"] == "standby"
             and d["reason"] in ("dead_farm_candidate", "cranny_release_lootable")
             and not (d["list_name"].lower().startswith("auto-dead-"))]
    if cands and mutated:
        cur_lists, cur_slots = _read_lists(page)
    for d in cands:
        if actions >= max_actions:
            break
        orig_now = find_slot(cur_slots, d["list_id"], d["slot_id"])
        if orig_now is None or orig_now.get("active") or running_attacks(orig_now):
            continue
        svid = d["source_village_id"]
        try:
            waiting = next((fl for fl in cur_lists if str(fl.get("name") or "").strip().lower() == "auto-dead-waiting"
                            and _int(fl.get("village_id")) == int(svid)), None)
            if waiting is None:
                from travian.automations.dead_farm import _create_managed_farm_list_ui
                if not _create_managed_farm_list_ui(page, int(svid), "auto-dead-waiting"):
                    summary["errors"].append(f"create_waiting:{d.get('source_village')}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                waiting = next((fl for fl in cur_lists if str(fl.get("name") or "").strip().lower() == "auto-dead-waiting"
                                and _int(fl.get("village_id")) == int(svid)), None)
                if waiting is None:
                    continue
                summary["created_lists"].append(f"auto-dead-waiting@{d.get('source_village')} id={waiting['id']}")
            wid = int(waiting["id"])
            present = [s for s in cur_slots if _int(s.get("list_id")) == wid
                       and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                if not _add_row(page, wid, d["x"], d["y"], (d["slot"].get("troops") or {})):
                    summary["errors"].append(f"add_waiting:{_label(d)}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                present = [s for s in cur_slots if _int(s.get("list_id")) == wid
                           and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                summary["errors"].append(f"waiting_row_unverified:{_label(d)}")
                continue
            if present[0].get("active"):
                _ensure_off(page, wid, present[0]["slot_id"])
            orig = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if orig is None or orig.get("active") or running_attacks(orig):
                continue
            if _delete(page, d["list_id"], d["slot_id"]):
                summary["moved"].append(f"{_label(d)} -> auto-dead-waiting#{wid}")
                actions += 1
                mutated = True
                if d["reason"] == "cranny_release_lootable":
                    _rel_tgt = _target_for_slot(ctx, d["slot"])
                    if _rel_tgt is not None:
                        _fr = str(_rel_tgt.get("fail_reason") or "")
                        if _fr.startswith(("observation_cranny_gt_warehouse", "zero_haul_cranny")):
                            try:
                                with _conn(db_path) as conn:
                                    conn.execute(
                                        "UPDATE dead_farm_targets SET state = 'scouted_ready', "
                                        "fail_reason = '', next_scout_after = NULL, slot_active = 0, updated_at = ? "
                                        "WHERE server = ? AND village_id = ?",
                                        (now, server, int(_rel_tgt["village_id"])),
                                    )
                            except sqlite3.Error as exc:
                                summary["errors"].append(f"cranny_release_db:{_label(d)}:{exc}"[:200])
                print(f"farm disposition moved {_label(d)} -> auto-dead-waiting#{wid} reason={d['reason']}", flush=True)
            else:
                summary["errors"].append(f"delete_original:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"standby:{_label(d)}:{type(exc).__name__}")

    # 3b. All reopens are executed by the check-lane planner under the central admission policy.
    reopens = [d for d in decisions if d["disposition"] == "reopen"]
    if reopens and mutated:
        cur_lists, cur_slots = _read_lists(page)
    if reopens:
        from travian.modules.farm_list import planner_reopen_rows
        remember_lists = cur_lists if (reopens and "cur_lists" in locals()) else lists
        from travian.modules.target_admission import remember as _remember
        _remember(remember_lists, cur_slots if "cur_slots" in locals() else slots)
        opened, errs = planner_reopen_rows(
            page, reopens, cur_slots if "cur_slots" in locals() else slots,
            admission_from_context(ctx), max_actions=max(0, max_actions - actions),
        )
        if opened:
            summary.setdefault("activated", []).extend(opened)
            actions += len(opened)
            mutated = True
        summary["errors"].extend(errs)

    linger = [d for d in decisions if d["disposition"] == "move_waiting"]
    if linger and mutated:
        cur_lists, cur_slots = _read_lists(page)
    for d in linger:
        if actions >= max_actions:
            break
        orig_now = find_slot(cur_slots, d["list_id"], d["slot_id"])
        if orig_now is None or orig_now.get("active") or running_attacks(orig_now):
            continue
        svid = d["source_village_id"]
        if svid is None:
            continue
        try:
            waiting = next((fl for fl in cur_lists if str(fl.get("name") or "").strip().lower() == "auto-dead-waiting"
                            and _int(fl.get("village_id")) == int(svid)), None)
            if waiting is None:
                from travian.automations.dead_farm import _create_managed_farm_list_ui
                if not _create_managed_farm_list_ui(page, int(svid), "auto-dead-waiting"):
                    summary["errors"].append(f"create_waiting:{d.get('source_village')}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                waiting = next((fl for fl in cur_lists if str(fl.get("name") or "").strip().lower() == "auto-dead-waiting"
                                and _int(fl.get("village_id")) == int(svid)), None)
                if waiting is None:
                    continue
                summary["created_lists"].append(f"auto-dead-waiting@{d.get('source_village')} id={waiting['id']}")
            wid = int(waiting["id"])
            present = [s for s in cur_slots if _int(s.get("list_id")) == wid
                       and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                if not _add_row(page, wid, d["x"], d["y"], ((d.get("slot") or {}).get("troops") or {})):
                    summary["errors"].append(f"add_waiting:{_label(d)}")
                    continue
                actions += 1
                cur_lists, cur_slots = _read_lists(page)
                present = [s for s in cur_slots if _int(s.get("list_id")) == wid
                           and _int(s.get("x")) == d["x"] and _int(s.get("y")) == d["y"]]
            if not present:
                summary["errors"].append(f"waiting_row_unverified:{_label(d)}")
                continue
            if present[0].get("active"):
                _ensure_off(page, wid, present[0]["slot_id"])
            orig = find_slot(cur_slots, d["list_id"], d["slot_id"])
            if orig is None or orig.get("active") or running_attacks(orig):
                continue
            if _delete(page, d["list_id"], d["slot_id"]):
                summary["moved"].append(f"{_label(d)} -> auto-dead-waiting#{wid} ({d['reason']})")
                actions += 1
                mutated = True
                cur_lists, cur_slots = _read_lists(page)
                print(f"farm disposition moved lingering {_label(d)} -> auto-dead-waiting#{wid} reason={d['reason']}", flush=True)
            else:
                summary["errors"].append(f"delete_original:{_label(d)}")
        except Exception as exc:
            summary["errors"].append(f"linger:{_label(d)}:{type(exc).__name__}")

    # 4. observation / standby rows must never be active
    if mutated:
        cur_lists, cur_slots = _read_lists(page)
    hold_names = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in cur_lists
                  if fl.get("id") is not None and is_holding_list(fl.get("name"))}
    for s in cur_slots:
        _lid = _int(s.get("list_id"))
        if _lid in hold_names and s.get("active") and s.get("slot_id") is not None:
            if _ensure_off(page, _lid, s["slot_id"]):
                summary["deactivated"].append(f"{hold_names[_lid]} {s.get('x')}|{s.get('y')}")

    if mutated:
        # refresh stored reasons after changes
        try:
            cur_lists, cur_slots = _read_lists(page)
            from travian.modules.farm_rules import classify_list
            by_list: dict[str, list] = {}
            for s in cur_slots:
                by_list.setdefault(str(s.get("list_id")), []).append(s)
            new_kinds = dict(kinds)
            for fl in cur_lists:
                k = str(fl["id"])
                if k not in new_kinds or new_kinds.get(k) == "empty":
                    new_kinds[k] = "farm" if is_holding_list(fl.get("name")) else classify_list(by_list.get(k, []))[0]
            decisions = classify_rows(cur_lists, cur_slots, new_kinds, rules_state, ctx, db_path, server)
            decisions = resolve_lingering_inactive(decisions, cur_lists, new_kinds, ctx, db_path, server)
            save_reasons(db_path, server, decisions, time.time())
        except Exception as exc:
            summary["errors"].append(f"refresh:{type(exc).__name__}")
    summary["after_reasons"] = {}
    for d in decisions:
        summary["after_reasons"][d["reason"]] = summary["after_reasons"].get(d["reason"], 0) + 1
    return summary
