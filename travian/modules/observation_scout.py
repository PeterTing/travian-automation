"""Periodic scouting and restart decisions for targets parked on 「觀察」 lists.

Peter 2026-12-23: observation lists are scouted periodically; after the scout report the bot
decides whether to demolish residence/palace/command center and restart the target on a normal
dead-farm list. If the cranny capacity is greater than the warehouse capacity, the target is
left on observation.

This module reuses the dead-farm scout state machine (scout_def_queued -> scout_res_queued) and
the catapult planner. It never sends raids itself; the observation list never sends.
"""
from __future__ import annotations

import json
import time
from typing import Any

from travian.presets.roi import CAP

from travian.modules.dead_farm_scout import (
    CRANNY_RESCOUT_COOLDOWN_HOURS,
    has_complete_defense_intel,
)

OBSERVATION_SCOUT_INTERVAL_HOURS = 24.0
OBSERVATION_CRANNY_INTERVAL_HOURS = CRANNY_RESCOUT_COOLDOWN_HOURS
OBS_RESTART = "observation_restart_ready"
OBS_RESTARTED = "observation_restarted"
OBS_CRANNY = "observation_cranny_gt_warehouse"
OBS_PREFIX = "observation_"

QUEUED = {"scout_def_queued", "scout_res_queued"}


def lootable_above_cranny(res: dict[str, Any] | None) -> int | None:
    """Total resources exceeding cranny across all 4 resources (wood/clay/iron/crop), or None if unknown."""
    if not res or res.get("cranny") is None:
        return None
    if res.get("lootable") is not None:
        return max(0, int(res["lootable"]))
    vals = [res.get(k) for k in ("wood", "clay", "iron", "crop")]
    if all(v is None for v in vals):
        return None
    cranny = int(res["cranny"])
    return sum(max(0, int(v or 0) - cranny) for v in vals)


def is_cranny_blocked(target: dict | None) -> bool:
    """True when marked cranny > warehouse AND stored scout intel does not show lootable > 0."""
    if not target:
        return False
    if not str(target.get("fail_reason") or "").startswith(OBS_CRANNY):
        return False
    loot = lootable_above_cranny(_resources(target))
    if loot is not None and loot > 0:
        return False
    return True


def load_cranny_blocked_coords(db_path, server: str) -> set[tuple[int, int]]:
    """Return (x, y) coordinates marked observation_cranny_gt_warehouse with no lootable > 0."""
    from pathlib import Path
    import sqlite3

    if not server or not db_path:
        return set()
    path = Path(db_path)
    if not path.exists():
        return set()
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        try:
            rows = con.execute(
                "SELECT x, y, resources_json FROM dead_farm_targets WHERE server = ? AND fail_reason LIKE ? "
                "AND x IS NOT NULL AND y IS NOT NULL",
                (str(server), f"{OBS_CRANNY}%"),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return set()
    blocked: set[tuple[int, int]] = set()
    for x, y, rj in rows:
        res = _resources({"resources_json": rj})
        loot = lootable_above_cranny(res)
        if loot is not None and loot > 0:
            continue
        blocked.add((int(x), int(y)))
    return blocked


def observation_restarted_at(target: dict | None) -> float:
    """Return unix timestamp when an observation target was restarted, or 0.0."""
    if not target:
        return 0.0
    reason = str(target.get("fail_reason") or "")
    if not reason.startswith(f"{OBS_RESTARTED}:"):
        return 0.0
    try:
        return float(reason.rsplit(":", 1)[1])
    except (TypeError, ValueError):
        return 0.0


def warehouse_lower_bound(res: dict[str, Any]) -> int:
    """Smallest warehouse capacity consistent with the scouted stock (min warehouse level 0 = 800)."""
    stock = max(int(res.get("wood") or 0), int(res.get("clay") or 0), int(res.get("iron") or 0), 800)
    for cap in CAP:
        if cap >= stock:
            return int(cap)
    return int(stock)


def cranny_exceeds_warehouse(res: dict[str, Any] | None, *, ever_hauled: bool) -> tuple[bool, str]:
    """(skip, detail). Any resource (including crop) strictly above cranny means the village IS
    lootable and must never be classified as cranny > warehouse."""
    if not res or res.get("cranny") is None:
        return False, "cranny_unknown"
    cranny = int(res["cranny"])
    loot = lootable_above_cranny(res)
    if loot is not None and loot > 0:
        return False, f"lootable={loot}>0 (cranny={cranny})"
    lb = warehouse_lower_bound(res)
    if cranny <= lb:
        return False, f"cranny={cranny}<=warehouse_lb={lb}"
    if ever_hauled:
        return False, f"cranny={cranny}>warehouse_lb={lb} but past raid hauled>0"
    return True, f"cranny={cranny}>warehouse_lb={lb} no past haul"


def _resources(t: dict) -> dict[str, Any] | None:
    raw = t.get("resources_json")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _defense_left(t: dict) -> int:
    return max(int(t.get("residence_level") or 0), int(t.get("palace_level") or 0),
               int(t.get("command_center_level") or 0))


def _wall_left(t: dict) -> int:
    return int(t.get("wall_level") or 0)


def is_residence_demolished(
    target: dict | None,
    *,
    demolished_vids: set[int] | None = None,
) -> bool:
    """True when residence/palace/CC are gone (0) and no defenders are present, regardless of wall.

    Peter 2026-12-25: once residence/palace has been demolished, a target must not stay in or
    re-enter 「觀察」 even if its wall is still standing.
    """
    if not target:
        return False
    if target.get("has_defenders"):
        return False
    if _defense_left(target) != 0:
        return False
    if target.get("residence_level") is not None:
        return True
    if demolished_vids:
        raw_vid = target.get("village_id")
        try:
            if raw_vid is not None and int(raw_vid) in demolished_vids:
                return True
        except (TypeError, ValueError):
            pass
    return False


def is_demolished_zero_defense(target: dict | None) -> bool:
    """True when residence/palace/CC and wall are known to be 0 and no defenders are present."""
    if not target:
        return False
    if target.get("has_defenders"):
        return False
    if target.get("residence_level") is None or target.get("wall_level") is None:
        return False
    return _defense_left(target) == 0 and _wall_left(target) == 0


OBS_WALL = "observation_wall_target"


def _is_protected_alliance(t: dict) -> str | None:
    name = str(t.get("alliance_name") or "").strip().upper()
    aid = t.get("alliance_id")
    if name == "ASI" or (aid is not None and int(aid) == 19):
        return "ASI"
    if name == "KOALA" or (aid is not None and int(aid) == 29):
        return "KOALA"
    return None


def _ever_hauled(conn, server: str, vid: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM raid_history WHERE server = ? AND village_id = ? "
        "AND (haul_wood + haul_clay + haul_iron) > 0 LIMIT 1",
        (server, vid),
    ).fetchone()
    return row is not None


def _latest_resource_scout_at(conn, server: str, vid: int) -> float:
    row = conn.execute(
        "SELECT MAX(created_at) FROM scout_reports WHERE server = ? AND village_id = ? AND scout_type = 'resources'",
        (server, vid),
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def _latest_defense_scout_at(conn, server: str, vid: int) -> float:
    row = conn.execute(
        "SELECT MAX(created_at) FROM scout_reports WHERE server = ? AND village_id = ? "
        "AND scout_type IN ('defense', 'both')",
        (server, vid),
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def observation_rows(lists: list[dict], slots: list[dict]) -> list[dict]:
    obs = {int(fl["id"]) for fl in lists or []
           if fl.get("id") is not None and str(fl.get("name") or "").strip() == "觀察"}
    return [sl for sl in slots or [] if sl.get("list_id") is not None and int(sl["list_id"]) in obs
            and sl.get("x") is not None and sl.get("y") is not None]


def run_observation_scouts(db, server: str, lists: list[dict], slots: list[dict], *,
                           now: float | None = None,
                           interval_hours: float = OBSERVATION_SCOUT_INTERVAL_HOURS,
                           cranny_interval_hours: float = OBSERVATION_CRANNY_INTERVAL_HOURS,
                           own_alliance_ids: set[int] | None = None,
                           own_player_ids: set[int] | None = None,
                           locked_player_ids: set[int] | None = None) -> dict[str, Any]:
    """Enroll observation targets into the scout queue when due, and decide after fresh intel."""
    from travian.modules.dead_farm_map import DeadFarmCandidate

    ts = time.time() if now is None else float(now)
    own_aids = {int(a) for a in (own_alliance_ids or ())}
    own_pids = {int(p) for p in (own_player_ids or ())}
    locked = {int(p) for p in (locked_player_ids or ())}
    out: dict[str, Any] = {"coords": set(), "enrolled": [], "queued": [], "decisions": {}, "skipped": []}
    rows = observation_rows(lists, slots)
    if not rows:
        return out

    with db._connect() as conn:
        latest = conn.execute("SELECT MAX(snapshot_date) FROM village_snapshots WHERE server = ?",
                              (server,)).fetchone()[0]
        snaps = {}
        if latest:
            for r in conn.execute(
                "SELECT village_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, "
                "alliance_name, population FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                (server, latest),
            ):
                snaps[(int(r["x"]), int(r["y"]))] = dict(r)

    seen: set[tuple[int, int]] = set()
    for sl in rows:
        xy = (int(sl["x"]), int(sl["y"]))
        if xy in seen:
            continue
        seen.add(xy)
        snap = snaps.get(xy)
        if not snap:
            out["skipped"].append(f"{xy[0]}|{xy[1]}:no_snapshot")
            continue
        vid = int(snap["village_id"])
        aid = snap.get("alliance_id")
        pid = snap.get("player_id")
        aname = str(snap.get("alliance_name") or "").strip().upper()
        if (aid is not None and int(aid) in own_aids) or aname == "ASI" or (pid is not None and int(pid) in own_pids):
            out["skipped"].append(f"{xy[0]}|{xy[1]}:own_alliance_ASI")
            continue
        if pid is not None and int(pid) in locked:
            out["skipped"].append(f"{xy[0]}|{xy[1]}:player_locked")
            continue
        out["coords"].add(xy)
        t = db.get_target(server, vid)
        if t is None:
            db.upsert_candidate(server, DeadFarmCandidate(
                village_id=vid, x=xy[0], y=xy[1], tribe_id=int(snap.get("tribe_id") or 5),
                village_name=str(snap.get("village_name") or ""),
                player_id=int(pid) if pid is not None else None,
                player_name=str(snap.get("player_name") or ""),
                alliance_id=int(aid) if aid is not None else None,
                alliance_name=str(snap.get("alliance_name") or ""),
                population=int(snap.get("population") or 0), inactive_days=0, distance=0.0,
            ), pending_list_name="manual:觀察", now=ts)
            db.update_target(server, vid, state="scout_def_queued", fail_reason="", next_scout_after=None,
                             slot_active=0, updated_at=ts)
            out["enrolled"].append(f"{xy[0]}|{xy[1]}")
            continue
        state = str(t.get("state") or "")
        reason = str(t.get("fail_reason") or "")
        if state in QUEUED:
            continue
        if state == "excluded":
            continue
        if (
            state == "scout_failed_inactive"
            and reason.startswith("zero_haul_cranny")
            and t.get("last_scout_at") is None
            and str(t.get("farm_list_name") or "") == "auto-dead-failed"
        ):
            # Undo the zero-haul lockout that overwrote a fresh observation enrollment before any
            # scout report arrived, so the target is scouted instead of waiting out the cooldown.
            db.update_target(server, vid, state="scout_def_queued", farm_list_name="manual:觀察",
                             fail_reason="", next_scout_after=None, slot_active=0, updated_at=ts)
            out["queued"].append(f"{xy[0]}|{xy[1]}:restore_after_zero_haul_lockout")
            continue
        with db._connect() as conn:
            res_at = _latest_resource_scout_at(conn, server, vid)
            def_at = _latest_defense_scout_at(conn, server, vid)
            hauled = _ever_hauled(conn, server, vid)
            if res_at <= 0 and _resources(t) and (_resources(t) or {}).get("cranny") is not None:
                res_at = float(t.get("last_scout_at") or 0.0)

        def _defer_missing_defense_intel(tag: str) -> bool:
            pending = t.get("next_scout_after")
            # A zero_haul_cranny cooldown set before entering 觀察 must not block fetching
            # missing defense/cranny intel when the last defense scout is already stale or absent.
            _ignore_zero_haul_cd = (
                reason.startswith("zero_haul_cranny")
                and (def_at <= 0 or ts - def_at >= interval_hours * 3600.0)
            )
            if not _ignore_zero_haul_cd and pending is not None and ts < float(pending):
                return False
            if def_at > 0 and ts - def_at < interval_hours * 3600.0:
                cooldown = def_at + interval_hours * 3600.0
                if pending is None or float(pending) < cooldown:
                    db.update_target(server, vid, next_scout_after=cooldown, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = f"defer:{tag}:recent_defense_report"
                return False
            db.update_target(server, vid, state="scout_def_queued", fail_reason="", next_scout_after=None, updated_at=ts)
            out["queued"].append(f"{xy[0]}|{xy[1]}:{tag}")
            return True

        # Decide once a resource scout newer than the last decision exists.
        # A target locked for zero_haul_cranny or a raid sword loss must wait for a fresh
        # scout after its cooldown (apply_scout_report clears zero_haul_cranny on fresh intel);
        # treating its stale pre-lockout res_at as a fresh decision caused observation ping-pong.
        is_zero_haul_lock = reason.startswith("zero_haul_cranny")
        decided_at = 0.0
        if reason.startswith(OBS_PREFIX) and ":" in reason:
            try:
                decided_at = float(reason.rsplit(":", 1)[1])
            except ValueError:
                decided_at = 0.0
        # For zero_haul_cranny, still classify cranny>warehouse or demolish standing defense/wall
        # once resource intel exists; only skip restarting already-demolished zero-haul targets so
        # stale resource reports cannot cause observation ping-pong.
        _allow_decision = (
            not reason.startswith(("raid_red_sword", "raid_yellow_sword"))
            and res_at > 0
            and res_at > decided_at
            and (
                not is_zero_haul_lock
                or cranny_exceeds_warehouse(_resources(t), ever_hauled=hauled)[0]
                or (_resources(t) or {}).get("cranny") is None
                or _defense_left(t) > 0
                or _wall_left(t) > 0
            )
        )
        if _allow_decision:
            res = _resources(t)
            protected = _is_protected_alliance(t) or _is_protected_alliance(snap)
            skip, detail = cranny_exceeds_warehouse(res, ever_hauled=hauled)
            if skip:
                cranny_cd_h = max(float(interval_hours), float(cranny_interval_hours))
                db.update_target(server, vid, state="scout_failed_inactive",
                                 fail_reason=f"{OBS_CRANNY}:{res_at:.0f}",
                                 next_scout_after=ts + cranny_cd_h * 3600.0, slot_active=0, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = f"leave:{detail}"
                continue
            if t.get("has_defenders") == 1:
                db.update_target(server, vid, state="scout_failed_inactive",
                                 fail_reason=f"observation_defenders:{res_at:.0f}",
                                 next_scout_after=ts + interval_hours * 3600.0, slot_active=0, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = "leave:defenders"
                continue
            if (_defense_left(t) > 0 or _wall_left(t) > 0) and protected == "KOALA":
                db.update_target(server, vid, state="scout_failed_inactive",
                                 fail_reason=f"observation_koala_defense:{res_at:.0f}",
                                 next_scout_after=ts + interval_hours * 3600.0, slot_active=0, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = "leave:koala_never_catapult"
                continue
            if _defense_left(t) > 0:
                # Existing catapult planner demolishes residence/palace/command center; it skips any
                # non-empty fail_reason and states outside scouted_ready/scout_res_queued/active.
                db.update_target(server, vid, state="scouted_ready", fail_reason="", next_scout_after=None,
                                 slot_active=0, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = f"catapult:defense={_defense_left(t)} {detail}"
                continue
            if all(t.get(c) is None for c in ("residence_level", "palace_level", "command_center_level")):
                # No defense intel yet: get a defense scout unless one recently returned or is in flight.
                _defer_missing_defense_intel("need_defense_intel")
                continue
            if t.get("wall_level") is None:
                _defer_missing_defense_intel("need_wall_intel")
                continue
            if _wall_left(t) > 0:
                # Residence/palace/CC gone but wall remains: demolish the wall before restart.
                db.update_target(server, vid, state="scouted_ready", fail_reason=OBS_WALL, next_scout_after=None,
                                 slot_active=0, updated_at=ts)
                out["decisions"][f"{xy[0]}|{xy[1]}"] = f"catapult:wall={_wall_left(t)} {detail}"
                continue
            db.update_target(server, vid, fail_reason=f"{OBS_RESTART}:{res_at:.0f}", slot_active=0, updated_at=ts)
            out["decisions"][f"{xy[0]}|{xy[1]}"] = f"restart:no_defense {detail}"
            continue

        # Waiting for catapult to finish: when the defense is gone, mark for restart.
        if state == "scouted_ready" and reason in ("", OBS_WALL) and _defense_left(t) == 0 and res_at > 0 \
                and t.get("residence_level") is not None:
            if t.get("wall_level") is None:
                _defer_missing_defense_intel("need_wall_intel")
                continue
            if _wall_left(t) > 0:
                if _is_protected_alliance(t) == "KOALA":
                    db.update_target(server, vid, state="scout_failed_inactive",
                                     fail_reason=f"observation_koala_defense:{res_at:.0f}",
                                     next_scout_after=ts + interval_hours * 3600.0, updated_at=ts)
                    out["decisions"][f"{xy[0]}|{xy[1]}"] = "leave:koala_never_catapult"
                elif reason != OBS_WALL:
                    db.update_target(server, vid, fail_reason=OBS_WALL, next_scout_after=None, updated_at=ts)
                    out["decisions"][f"{xy[0]}|{xy[1]}"] = f"catapult:wall={_wall_left(t)}"
                continue  # wall catapult pending
            db.update_target(server, vid, fail_reason=f"{OBS_RESTART}:{res_at:.0f}", updated_at=ts)
            out["decisions"][f"{xy[0]}|{xy[1]}"] = "restart:defense_cleared"
            continue
        if state == "scouted_ready" and not reason and _defense_left(t) > 0:
            continue  # catapult pending

        # Unblock zero_haul_cranny observation targets that lack complete defense intel or
        # have never been resource-scouted with cranny intel: without intel neither cranny
        # classification nor catapult demolition can run.
        if (
            state == "scout_failed_inactive"
            and is_zero_haul_lock
            and t.get("has_defenders") == 0
            and not has_complete_defense_intel(t)
            and (_is_protected_alliance(t) or _is_protected_alliance(snap)) != "KOALA"
        ):
            db.update_target(
                server,
                vid,
                state="scout_def_queued",
                fail_reason=reason,
                next_scout_after=None,
                slot_active=0,
                updated_at=ts,
            )
            out["queued"].append(f"{xy[0]}|{xy[1]}:need_def_intel_for_observation")
            continue
        if (
            state == "scout_failed_inactive"
            and is_zero_haul_lock
            and res_at <= 0
            and t.get("has_defenders") == 0
            and has_complete_defense_intel(t)
            and (_defense_left(t) > 0 or _wall_left(t) > 0)
            and (_is_protected_alliance(t) or _is_protected_alliance(snap)) != "KOALA"
        ):
            db.update_target(
                server,
                vid,
                state="scout_res_queued",
                fail_reason=reason,
                next_scout_after=None,
                slot_active=0,
                updated_at=ts,
            )
            out["queued"].append(f"{xy[0]}|{xy[1]}:need_res_intel_for_demolition")
            continue

        # Periodic rescout.
        last = float(t.get("last_scout_at") or 0.0)
        pending = t.get("next_scout_after")
        if pending is not None and ts < float(pending) and not reason.startswith(OBS_RESTART):
            continue
        if reason.startswith(OBS_RESTART):
            continue
        is_cranny_hold = reason.startswith("zero_haul_cranny") or reason.startswith(OBS_CRANNY)
        effective_interval_h = (
            max(float(interval_hours), float(cranny_interval_hours))
            if is_cranny_hold
            else float(interval_hours)
        )
        if ts - last >= effective_interval_h * 3600.0 or (
            reason.startswith(OBS_PREFIX)
            and not is_cranny_hold
            and pending is not None
            and ts >= float(pending)
        ):
            # When defense buildings are already known clean on a cranny-held target,
            # recheck resources directly instead of repeating a defense+resource pair.
            next_state = (
                "scout_res_queued"
                if (
                    is_cranny_hold
                    and t.get("has_defenders") == 0
                    and has_complete_defense_intel(t)
                    and res_at > 0
                )
                else "scout_def_queued"
            )
            db.update_target(
                server,
                vid,
                state=next_state,
                fail_reason=(reason if is_cranny_hold else ""),
                next_scout_after=None,
                slot_active=0,
                updated_at=ts,
            )
            out["queued"].append(f"{xy[0]}|{xy[1]}")
    return out
