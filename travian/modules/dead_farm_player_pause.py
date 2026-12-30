"""Player-wide farm-list pause when a target village suddenly has troops.

Trigger (either):
  (a) a scout report showing defenders (has_defenders=1) or a scout wiped out by defenders
      (scout_lost > 0, which hides the defender table), or
  (b) a red/yellow sword (raid with losses / lost fight) in raid_history or in the live
      lastRaid icon of a non-oasis farm-list row.

When triggered, EVERY village owned by that target's player is switched off across ALL
non-oasis farm lists (auto-dead-* and manual lists). Oasis lists are never touched.
The lockout is persisted per player in SQLite (player_troop_lockouts) so later cycles keep
those villages off and never re-add / re-enable them until the lock is explicitly cleared.
One Traditional-Chinese Telegram alert is sent per incident (deduplicated by incident_key).
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

PLAYER_LOCK_SCHEMA = """
CREATE TABLE IF NOT EXISTS player_troop_lockouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server TEXT NOT NULL,
    player_id INTEGER NOT NULL,
    player_name TEXT NOT NULL DEFAULT '',
    trigger_village_id INTEGER,
    trigger_x INTEGER,
    trigger_y INTEGER,
    reason TEXT NOT NULL,
    incident_key TEXT NOT NULL,
    evidence_at REAL,
    locked_at REAL NOT NULL,
    notified_at REAL,
    notify_status TEXT,
    notify_attempts INTEGER NOT NULL DEFAULT 0,
    notify_next_retry_at REAL,
    paused_json TEXT NOT NULL DEFAULT '[]',
    cleared_at REAL,
    cleared_by TEXT,
    UNIQUE(server, incident_key)
);
CREATE INDEX IF NOT EXISTS idx_player_troop_lockouts_player
    ON player_troop_lockouts (server, player_id, cleared_at);
"""

MAX_NOTIFY_ATTEMPTS = 5
NOTIFY_RETRY_BACKOFF_SECONDS = (60.0, 180.0, 600.0, 1800.0)

# Nature / Natar villages are NPC villages that all belong to the single "Natars" player.
# One Natar village losing a raid does not mean the other Natar villages have troops, and a
# player-wide pause would switch off ~100+ Natar farm rows. Nature stays on the per-village
# sword / scout lockouts instead.
NATURE_PLAYER_IDS = {1}
NATURE_PLAYER_NAMES = {"natars", "nature"}

_OASIS_NAME_TOKENS = ("oasis", "wood-crop", "brick-iron", "brick-icon")
_NON_RAID_NAME_TOKENS = ("timer", "spawn", "wait-scout", "wait scout", "觀察", "山洞大於倉庫")

# notify_status values meaning this player's lock was already handled (alert sent or
# deliberately kept silent); a later incident with no newly paused row must not re-alert.
HANDLED_NOTIFY_STATUSES = frozenset({
    "sent",
    "silent_backfill_no_active_rows",
    "already_notified_player",
    "silent_no_active_rows",
})

REASON_LABELS = {
    "scout_defenders": "偵查發現防兵",
    "scout_losses": "偵查發現防兵（偵察兵全滅）",
    "sword_loss": "紅黃劍或掉兵",
    "catapult_defenders": "投石車攻擊發現防兵",
    "catapult_yellow_sword": "投石車攻擊黃劍掉兵",
    "catapult_red_sword": "投石車攻擊紅劍全滅",
}


def ensure_player_lock_schema(store) -> None:
    with store._connect() as conn:
        conn.executescript(PLAYER_LOCK_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(player_troop_lockouts)").fetchall()}
        if "notify_attempts" not in cols:
            conn.execute("ALTER TABLE player_troop_lockouts ADD COLUMN notify_attempts INTEGER NOT NULL DEFAULT 0")
        if "notify_next_retry_at" not in cols:
            conn.execute("ALTER TABLE player_troop_lockouts ADD COLUMN notify_next_retry_at REAL")


def _notify_backoff(attempts: int) -> float:
    idx = max(0, min(int(attempts) - 1, len(NOTIFY_RETRY_BACKOFF_SECONDS) - 1))
    return NOTIFY_RETRY_BACKOFF_SECONDS[idx]


def _is_retryable_error(row: dict[str, Any], ts: float) -> bool:
    status = str(row.get("notify_status") or "")
    if not status.startswith("error:"):
        return False
    attempts = int(row.get("notify_attempts") or 0)
    if attempts >= MAX_NOTIFY_ATTEMPTS:
        return False
    next_retry = row.get("notify_next_retry_at")
    if next_retry is not None and ts < float(next_retry):
        return False
    return True


def _record_notify_result(
    store,
    pending: list[dict[str, Any]],
    *,
    ts: float,
    error_type: str | None,
) -> str:
    """Persist send result with bounded retry count and backoff. Returns final status string."""
    with store._connect() as conn:
        if error_type is None:
            for i in pending:
                attempts = int(i.get("notify_attempts") or 0) + 1
                conn.execute(
                    "UPDATE player_troop_lockouts "
                    "SET notified_at = ?, notify_status = 'sent', notify_attempts = ?, notify_next_retry_at = NULL "
                    "WHERE id = ?",
                    (ts, attempts, int(i["id"])),
                )
            return "sent"
        last_status = f"error:{error_type}"
        for i in pending:
            attempts = int(i.get("notify_attempts") or 0) + 1
            if attempts >= MAX_NOTIFY_ATTEMPTS:
                st = f"error_exhausted:{error_type}"
                next_at = None
            else:
                st = f"error:{error_type}"
                next_at = ts + _notify_backoff(attempts)
            conn.execute(
                "UPDATE player_troop_lockouts "
                "SET notify_status = ?, notify_attempts = ?, notify_next_retry_at = ? "
                "WHERE id = ?",
                (st, attempts, next_at, int(i["id"])),
            )
            last_status = st
        return last_status


def retry_failed_player_pause_alerts(
    store,
    server: str,
    *,
    now: float | None = None,
    sender: Callable[[str], Any] | None = None,
    owners: OwnerIndex | None = None,
) -> dict[str, Any]:
    """Retry due failed player_pause Telegram alerts (bounded, backoff, no duplicates)."""
    ts = time.time() if now is None else float(now)
    summary: dict[str, Any] = {"due": 0, "alerts_sent": 0, "alert_errors": 0, "alerts_deduped": 0}
    ensure_player_lock_schema(store)
    with store._connect() as conn:
        failed_pids = [
            int(r[0])
            for r in conn.execute(
                "SELECT DISTINCT player_id FROM player_troop_lockouts "
                "WHERE server = ? AND cleared_at IS NULL AND notified_at IS NULL AND notify_status LIKE 'error:%' "
                "ORDER BY player_id",
                (server,),
            )
        ]
        if not failed_pids:
            return summary
        incidents = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM player_troop_lockouts WHERE server = ? AND cleared_at IS NULL ORDER BY id",
                (server,),
            )
        ]
    send = sender or _default_sender
    owner_idx = owners if owners is not None else load_owner_index(store, server)
    for pid in failed_pids:
        p_incs = [i for i in incidents if int(i["player_id"]) == pid]
        pending = [i for i in p_incs if i.get("notified_at") is None and _is_retryable_error(i, ts)]
        if not pending:
            continue
        pending_ids = {int(i["id"]) for i in pending}
        already_notified = any(
            int(i["id"]) not in pending_ids and str(i.get("notify_status") or "") in HANDLED_NOTIFY_STATUSES
            for i in p_incs
        )
        if already_notified:
            with store._connect() as conn:
                conn.executemany(
                    "UPDATE player_troop_lockouts SET notify_status = 'already_notified_player', notify_next_retry_at = NULL "
                    "WHERE id = ?",
                    [(int(i["id"]),) for i in pending],
                )
            summary["alerts_deduped"] += 1
            print(
                f"dead_farm: player_pause alert retry suppressed (already notified) player="
                f"{p_incs[0].get('player_name') or ''}({pid}) incidents={len(pending)}",
                flush=True,
            )
            continue
        summary["due"] += 1
        name = str(p_incs[0].get("player_name") or "")
        # Include any rows paused across the pending incidents so the retry text matches reality.
        paused_rows: list[dict[str, Any]] = []
        seen_paused: set[tuple[Any, Any, Any, Any]] = set()
        for inc in pending:
            try:
                raw_paused = json.loads(inc.get("paused_json") or "[]")
            except Exception:
                raw_paused = []
            for r in raw_paused if isinstance(raw_paused, list) else []:
                if not isinstance(r, dict):
                    continue
                pk = (r.get("list"), r.get("village"), r.get("x"), r.get("y"))
                if pk in seen_paused:
                    continue
                seen_paused.add(pk)
                paused_rows.append({
                    "list_name": r.get("list") or r.get("list_name") or "",
                    "owner_village_id": r.get("village") if r.get("village") is not None else r.get("owner_village_id"),
                    "x": r.get("x"),
                    "y": r.get("y"),
                })
        text = format_player_pause_alert(
            pid, name, pending, paused_rows, villages_total=len(owner_idx.villages_of(pid)) or None
        )
        try:
            send(text)
            err_type = None
            summary["alerts_sent"] += 1
        except Exception as exc:
            err_type = type(exc).__name__
            summary["alert_errors"] += 1
        status = _record_notify_result(store, pending, ts=ts, error_type=err_type)
        print(
            f"dead_farm: player_pause alert retry player={name}({pid}) incidents={len(pending)} "
            f"paused={len(paused_rows)} status={status}",
            flush=True,
        )
    return summary


def is_oasis_farm_list(farm_list: dict[str, Any], slots: list[dict[str, Any]]) -> bool:
    """True for oasis lists (never touched) and for non-raid lists such as timers/scout waits."""
    low = str(farm_list.get("name") or "").strip().lower()
    if any(tok in low for tok in _OASIS_NAME_TOKENS):
        return True
    if low == "scout" or any(tok in low for tok in _NON_RAID_NAME_TOKENS):
        return True
    try:
        from travian.modules.farm_send import _list_kind_for_priority

        if _list_kind_for_priority(farm_list, slots) == "oasis":
            return True
    except Exception:
        pass
    try:
        from travian.modules.farm_rules import is_oasis_row

        village_rows = 0
        oasis_rows = 0
        for sl in slots:
            if sl.get("x") is None:
                continue
            if is_oasis_row(sl)[0]:
                oasis_rows += 1
            else:
                village_rows += 1
        if oasis_rows and not village_rows:
            return True
    except Exception:
        pass
    return False


def is_nature_player(player_id: Any, player_name: Any) -> bool:
    try:
        if int(player_id or 0) in NATURE_PLAYER_IDS:
            return True
    except (TypeError, ValueError):
        pass
    return str(player_name or "").strip().lower() in NATURE_PLAYER_NAMES


def _slot_colour(slot: dict[str, Any]) -> str | None:
    try:
        from travian.modules.patrol import sword_color
    except Exception:
        sword_color = None
    for key in ("icon", "raid_class"):
        val = slot.get(key)
        if sword_color is not None:
            c = sword_color(val)
            if c:
                return c
        s = str(val or "").strip().lower()
        if s == "3" or "lost" in s:
            return "red"
        if s == "2" or ("withlosses" in s and "withoutlosses" not in s):
            return "yellow"
        if s == "1" or "withoutlosses" in s:
            return "green"
    return None


def _as_ts(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 1_000_000_000 else None


class OwnerIndex:
    """Coordinate / village-id -> owner lookup from map snapshots (latest wins) + targets."""

    def __init__(self) -> None:
        self.by_xy: dict[tuple[int, int], dict[str, Any]] = {}
        self.by_vid: dict[int, dict[str, Any]] = {}
        self.latest_by_player: dict[int, list[dict[str, Any]]] = {}

    def owner_for(self, x: Any, y: Any, target_id: Any = None) -> dict[str, Any] | None:
        if x is not None and y is not None:
            o = self.by_xy.get((int(x), int(y)))
            if o:
                return o
        if target_id:
            return self.by_vid.get(int(target_id))
        return None

    def villages_of(self, player_id: int) -> list[dict[str, Any]]:
        return list(self.latest_by_player.get(int(player_id), []))


def load_owner_index(store, server: str) -> OwnerIndex:
    idx = OwnerIndex()
    with store._connect() as conn:
        dates = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT snapshot_date FROM village_snapshots WHERE server = ? ORDER BY snapshot_date",
                (server,),
            )
        ]
        for dt in dates:
            for r in conn.execute(
                "SELECT village_id, x, y, player_id, player_name, alliance_name FROM village_snapshots "
                "WHERE server = ? AND snapshot_date = ?",
                (server, dt),
            ):
                rec = dict(r)
                idx.by_xy[(int(r["x"]), int(r["y"]))] = rec
                idx.by_vid[int(r["village_id"])] = rec
        if dates:
            for r in conn.execute(
                "SELECT village_id, x, y, player_id, player_name, alliance_name FROM village_snapshots "
                "WHERE server = ? AND snapshot_date = ?",
                (server, dates[-1]),
            ):
                if int(r["player_id"] or 0) > 0:
                    idx.latest_by_player.setdefault(int(r["player_id"]), []).append(dict(r))
        for r in conn.execute(
            "SELECT village_id, x, y, player_id, player_name, alliance_name FROM dead_farm_targets WHERE server = ?",
            (server,),
        ):
            rec = dict(r)
            idx.by_xy.setdefault((int(r["x"]), int(r["y"])), rec)
            idx.by_vid.setdefault(int(r["village_id"]), rec)
            pid = int(r["player_id"] or 0)
            if pid > 0 and not dates:
                idx.latest_by_player.setdefault(pid, []).append(rec)
    return idx



def _passive_defense_by_village(store, server: str) -> dict[int, tuple[int, int]]:
    """Return {village_id: (wall_level, max_residence_like_level)} from known target intel."""
    out: dict[int, tuple[int, int]] = {}
    try:
        with store._connect() as conn:
            for r in conn.execute(
                "SELECT village_id, wall_level, residence_level, palace_level, command_center_level "
                "FROM dead_farm_targets WHERE server = ?",
                (server,),
            ):
                wall = max(0, int(r["wall_level"] or 0))
                res_like = max(
                    0,
                    int(r["residence_level"] or 0),
                    int(r["palace_level"] or 0),
                    int(r["command_center_level"] or 0),
                )
                if wall > 0 or res_like > 0:
                    out[int(r["village_id"])] = (wall, res_like)
    except Exception:
        pass
    return out


def _undersized_wave(
    slot: dict[str, Any],
    source_tribe: int | None,
    target_tribe: int | None,
    *,
    passive_defense: tuple[int, int] | None = None,
) -> bool:
    """True when the slot's wave is below the zero-loss floor against known passive defence.

    A red/yellow sword from such a wave (e.g. 1 t1 against base defence 10, or 4 t1 against
    a known lv8 wall) means our wave was too small for the village's passive defence, not that
    the target has defenders, so it must not lock the whole player.
    """
    troops = slot.get("troops") or slot.get("troop") or {}
    if not isinstance(troops, dict) or not source_tribe:
        return False
    units = {str(u): int(c or 0) for u, c in troops.items() if int(c or 0) > 0 and str(u) != "t10"}
    if not units:
        return False
    try:
        from travian.modules.dead_farm_combat import min_troops_for_unit, solve_min_zero_loss_troops
    except Exception:
        return False
    wall_lv = max(0, int(passive_defense[0])) if passive_defense else 0
    res_lv = max(0, int(passive_defense[1])) if passive_defense else 0
    floors = []
    for u in units:
        floor = max(1, int(min_troops_for_unit(int(source_tribe), u) or 1))
        try:
            sol = solve_min_zero_loss_troops(
                attacker_tribe=int(source_tribe),
                unit=u,
                defender_tribe=int(target_tribe or 1),
                wall_level=wall_lv,
                residence_level=res_lv,
            )
        except Exception:
            sol = None
        if sol is not None:
            floor = max(floor, int(sol.n_min))
        elif wall_lv > 0 or res_lv > 0:
            # Passive defence is so high that no zero-loss wave exists up to MAX_SOLVER_TROOPS:
            # any normal farm-list raid wave is guaranteed to take passive losses.
            return True
        floors.append(floor)
    if not floors:
        return False
    return sum(units.values()) < min(floors)



def _wiped_by_earlier_undersized_wave(
    slot: dict[str, Any],
    source_tribe: int | None,
    target_tribe: int | None,
    scouted_defenders: set[int] | None = None,
    target_vid: int | None = None,
) -> bool:
    """Red total wipe (no loot) on a single t1 row sitting at exactly the zero-loss floor.

    Farm-list raids take a round trip; a t1=1 wave sent before manual_opt restored the row to
    t1=2 can land after the restore, so the slot now shows t1=2 while the wipe came from t1=1.
    Only applies when no scout report ever saw defenders in that village.
    """
    if _slot_colour(slot) != "red":
        return False
    haul = slot.get("last_raid_haul")
    try:
        if haul is None or float(haul) > 0:
            return False
    except (TypeError, ValueError):
        return False
    troops = slot.get("troops") or slot.get("troop") or {}
    if not isinstance(troops, dict) or not source_tribe:
        return False
    units = {str(u): int(c or 0) for u, c in troops.items() if int(c or 0) > 0 and str(u) != "t10"}
    if list(units) != ["t1"]:
        return False
    try:
        from travian.modules.dead_farm_combat import min_troops_for_unit, solve_min_zero_loss_troops
        floor = max(1, int(min_troops_for_unit(int(source_tribe), "t1") or 1))
        sol = solve_min_zero_loss_troops(
            attacker_tribe=int(source_tribe), unit="t1", defender_tribe=int(target_tribe or 1)
        )
        if sol is not None:
            floor = max(floor, int(sol.n_min))
    except Exception:
        return False
    if units["t1"] > floor:
        return False
    if scouted_defenders and target_vid is not None and int(target_vid) in scouted_defenders:
        return False
    slot["_pp_target_vid"] = target_vid
    return True


def _villages_with_scouted_defenders(store, server: str) -> set[int]:
    out: set[int] = set()
    try:
        with store._connect() as conn:
            for r in conn.execute(
                "SELECT DISTINCT village_id FROM scout_reports WHERE server = ? AND has_defenders = 1", (server,)
            ):
                out.add(int(r[0]))
            for r in conn.execute(
                "SELECT village_id FROM dead_farm_targets WHERE server = ? AND has_defenders = 1", (server,)
            ):
                out.add(int(r[0]))
    except Exception:
        pass
    return out


def _tribe_by_village(store, server: str) -> dict[int, int]:
    out: dict[int, int] = {}
    try:
        with store._connect() as conn:
            dates = [r[0] for r in conn.execute(
                "SELECT DISTINCT snapshot_date FROM village_snapshots WHERE server = ? ORDER BY snapshot_date",
                (server,),
            )]
            if dates:
                for r in conn.execute(
                    "SELECT village_id, tribe_id FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                    (server, dates[-1]),
                ):
                    out[int(r[0])] = int(r[1] or 0)
            for r in conn.execute("SELECT village_id, tribe_id FROM dead_farm_targets WHERE server = ?", (server,)):
                out.setdefault(int(r[0]), int(r[1] or 0))
    except Exception:
        pass
    return out

def collect_troop_triggers(
    store,
    server: str,
    owners: OwnerIndex,
    *,
    farm_lists: list[dict[str, Any]] | None = None,
    slots: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return trigger events: village_id, x, y, player_id, player_name, reason, evidence_at, incident_key."""
    raw: list[tuple[int, str, float | None, str]] = []  # (village_id, reason, evidence_at, evidence_id)
    with store._connect() as conn:
        for r in conn.execute(
            "SELECT id, village_id, report_id, has_defenders, scout_lost, created_at FROM scout_reports "
            "WHERE server = ? AND (has_defenders = 1 OR scout_lost > 0)",
            (server,),
        ):
            reason = "scout_defenders" if int(r["has_defenders"] or 0) else "scout_losses"
            raw.append((int(r["village_id"]), reason, float(r["created_at"] or 0) or None, f"scout:{r['report_id'] or r['id']}"))
        for r in conn.execute(
            "SELECT village_id, fail_reason, last_scout_at, updated_at FROM dead_farm_targets WHERE server = ? "
            "AND (fail_reason IN ('scout_losses', 'defenders_present', 'recent_raid_loss') "
            "OR fail_reason LIKE 'raid_red_sword%' OR fail_reason LIKE 'raid_yellow_sword%')",
            (server,),
        ):
            fr = str(r["fail_reason"] or "")
            if fr == "defenders_present":
                reason = "scout_defenders"
            elif fr == "scout_losses":
                reason = "scout_losses"
            else:
                reason = "sword_loss"
            at = r["last_scout_at"] or r["updated_at"]
            raw.append((int(r["village_id"]), reason, float(at) if at else None, f"target:{r['village_id']}:{fr}"))
        raid_rows = list(
            conn.execute(
                "SELECT id, village_id, source_village_id, sent_troops_json, sword_color, raided_at "
                "FROM raid_history WHERE server = ? AND sword_color IN ('red', 'yellow')",
                (server,),
            )
        )

    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)
    name_by_lid: dict[int, dict] = {int(fl["id"]): fl for fl in (farm_lists or []) if fl.get("id") is not None}
    tribes = _tribe_by_village(store, server)
    passive_defs = _passive_defense_by_village(store, server)
    scouted_defenders = _villages_with_scouted_defenders(store, server)
    undersized_vids: set[int] = set()
    adequate_vids: set[int] = set()

    for r in raid_rows:
        r_vid = int(r["village_id"])
        r_src = r["source_village_id"]
        r_troops: dict[str, Any] = {}
        try:
            parsed = json.loads(r["sent_troops_json"] or "{}")
            if isinstance(parsed, dict):
                r_troops = parsed
        except Exception:
            r_troops = {}
        r_src_tribe = tribes.get(int(r_src)) if r_src is not None else None
        r_tgt_tribe = tribes.get(r_vid)
        r_pd = passive_defs.get(r_vid)
        if r_troops and r_src_tribe and _undersized_wave(
            {"troops": r_troops}, r_src_tribe, r_tgt_tribe, passive_defense=r_pd
        ):
            undersized_vids.add(r_vid)
            continue
        if r_troops and r_src_tribe:
            adequate_vids.add(r_vid)
        raw.append((r_vid, "sword_loss", float(r["raided_at"] or 0) or None, f"raid:{r['id']}"))

    for lid, fl in name_by_lid.items():
        lslots = rows_by_lid.get(lid, [])
        if is_oasis_farm_list(fl, lslots):
            continue
        src_vid = fl.get("village_id")
        for sl in lslots:
            if sl.get("x") is None or sl.get("y") is None:
                continue
            if _slot_colour(sl) not in {"red", "yellow"}:
                continue
            skip_live = False
            o_chk = owners.owner_for(sl.get("x"), sl.get("y"), sl.get("target_id"))
            if o_chk:
                src_tribe = tribes.get(int(src_vid)) if src_vid is not None else None
                if src_tribe is None and sl.get("village_id") is not None:
                    src_tribe = tribes.get(int(sl["village_id"]))
                tgt_tribe = tribes.get(int(o_chk["village_id"]))
                _tv = int(o_chk["village_id"])
                _pd = passive_defs.get(_tv)
                if _undersized_wave(sl, src_tribe, tgt_tribe, passive_defense=_pd) or _wiped_by_earlier_undersized_wave(
                    sl, src_tribe, tgt_tribe, scouted_defenders, _tv
                ):
                    undersized_vids.add(int(o_chk["village_id"]))
                    skip_live = True
                else:
                    adequate_vids.add(int(o_chk["village_id"]))
            o = owners.owner_for(sl.get("x"), sl.get("y"), sl.get("target_id"))
            if not o or skip_live:
                continue
            at = _as_ts(sl.get("raid_at"))
            raw.append((int(o["village_id"]), "sword_loss", at, f"live:{sl.get('slot_id')}:{sl.get('raid_at') or ''}"))

    undersized_only = undersized_vids - adequate_vids
    if undersized_only:
        raw = [
            item for item in raw
            if not (item[1] == "sword_loss" and int(item[0]) in undersized_only)
        ]
    events: dict[str, dict[str, Any]] = {}
    for vid, reason, at, evid in raw:
        o = owners.by_vid.get(int(vid))
        if not o or int(o.get("player_id") or 0) <= 0:
            continue
        pid = int(o["player_id"])
        # One incident per trigger village + reason kind; evidence id keeps separate reports apart
        # only when they are distinct scout reports. Sword evidence for the same village is one incident.
        if reason == "sword_loss":
            key = f"p{pid}:v{vid}:sword"
        elif evid.startswith("scout:"):
            key = f"p{pid}:v{vid}:{evid}"
        else:
            key = f"p{pid}:v{vid}:{reason}"
        ev = events.get(key)
        if ev is None:
            events[key] = {
                "incident_key": key,
                "village_id": int(vid),
                "x": int(o["x"]),
                "y": int(o["y"]),
                "player_id": pid,
                "player_name": str(o.get("player_name") or ""),
                "reason": reason,
                "evidence_at": at,
            }
        elif at and (ev.get("evidence_at") is None or at > ev["evidence_at"]):
            ev["evidence_at"] = at
    # A village with both a scout-loss target marker and scout reports: keep the report incidents.
    scout_report_villages = {
        (e["village_id"], e["reason"]) for e in events.values() if ":scout:" in e["incident_key"]
    }
    out = []
    for e in events.values():
        if ":scout:" not in e["incident_key"] and e["reason"] in {"scout_losses", "scout_defenders"}:
            if (e["village_id"], e["reason"]) in scout_report_villages:
                continue
        out.append(e)
    return out


def active_player_locks(store, server: str) -> dict[int, dict[str, Any]]:
    ensure_player_lock_schema(store)
    out: dict[int, dict[str, Any]] = {}
    with store._connect() as conn:
        for r in conn.execute(
            "SELECT * FROM player_troop_lockouts WHERE server = ? AND cleared_at IS NULL ORDER BY locked_at",
            (server,),
        ):
            out.setdefault(int(r["player_id"]), dict(r))
    return out


def locked_player_coords(store, server: str, owners: OwnerIndex | None = None) -> set[tuple[int, int]]:
    owners = owners or load_owner_index(store, server)
    coords: set[tuple[int, int]] = set()
    for pid in active_player_locks(store, server):
        for v in owners.villages_of(pid):
            coords.add((int(v["x"]), int(v["y"])))
    # Villages that changed hands: also lock any coordinate currently owned by a locked player
    locked = set(active_player_locks(store, server))
    for xy, o in owners.by_xy.items():
        if int(o.get("player_id") or 0) in locked:
            coords.add(xy)
    return coords


def clear_player_lock(store, server: str, player_id: int, *, by: str = "manual", now: float | None = None) -> int:
    """Explicitly clear a player's troop lockout (after verifying the player's villages are safe)."""
    ensure_player_lock_schema(store)
    ts = time.time() if now is None else float(now)
    with store._connect() as conn:
        cur = conn.execute(
            "UPDATE player_troop_lockouts SET cleared_at = ?, cleared_by = ? WHERE server = ? AND player_id = ? "
            "AND cleared_at IS NULL",
            (ts, by, server, int(player_id)),
        )
        return int(cur.rowcount or 0)


def record_trigger_incidents(
    store,
    server: str,
    events: list[dict[str, Any]],
    *,
    own_player_ids: set[int] | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Insert new incidents (deduplicated by incident_key). Returns newly inserted rows."""
    ensure_player_lock_schema(store)
    ts = time.time() if now is None else float(now)
    own = {int(p) for p in (own_player_ids or set())}
    new_rows: list[dict[str, Any]] = []
    with store._connect() as conn:
        for e in events:
            pid = int(e["player_id"])
            if pid in own or is_nature_player(pid, e.get("player_name")):
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO player_troop_lockouts (server, player_id, player_name, trigger_village_id, "
                "trigger_x, trigger_y, reason, incident_key, evidence_at, locked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    server, pid, e.get("player_name") or "", int(e["village_id"]), int(e["x"]), int(e["y"]),
                    e["reason"], e["incident_key"], e.get("evidence_at"), ts,
                ),
            )
            if cur.rowcount:
                new_rows.append(dict(e))
    return new_rows


def find_active_locked_rows(
    farm_lists: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    owners: OwnerIndex,
    locked_players: set[int],
) -> list[dict[str, Any]]:
    rows_by_lid: dict[int, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(int(sl["list_id"]), []).append(sl)
    out = []
    for fl in farm_lists or []:
        if fl.get("id") is None:
            continue
        lid = int(fl["id"])
        lslots = rows_by_lid.get(lid, [])
        if is_oasis_farm_list(fl, lslots):
            continue
        for sl in lslots:
            if not sl.get("active") or sl.get("x") is None or sl.get("y") is None:
                continue
            o = owners.owner_for(sl.get("x"), sl.get("y"), sl.get("target_id"))
            if not o:
                continue
            pid = int(o.get("player_id") or 0)
            if pid in locked_players:
                out.append({
                    "list_id": lid,
                    "list_name": str(fl.get("name") or "").strip(),
                    "owner_village_id": fl.get("village_id"),
                    "slot_id": sl.get("slot_id"),
                    "x": int(sl["x"]),
                    "y": int(sl["y"]),
                    "player_id": pid,
                    "player_name": str(o.get("player_name") or ""),
                    "target_village_id": int(o.get("village_id") or 0),
                })
    return out


def pause_rows(page, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    from travian.modules.farm_list import deactivate_slot, open_farm_lists
    from travian.modules.farm_manager import is_finder_role
    from travian.modules.manual_farm_optimizer import _scroll_slot_into_dom

    paused: list[dict[str, Any]] = []
    errors: list[str] = []
    if not rows or is_finder_role():
        return paused, errors
    open_farm_lists(page, fresh=True)
    for r in rows:
        ok = False
        try:
            _scroll_slot_into_dom(page, int(r["list_id"]), r["slot_id"])
            ok = bool(deactivate_slot(page, int(r["list_id"]), r["slot_id"]))
            if not ok:
                open_farm_lists(page, fresh=True)
                _scroll_slot_into_dom(page, int(r["list_id"]), r["slot_id"])
                ok = bool(deactivate_slot(page, int(r["list_id"]), r["slot_id"]))
        except Exception as exc:
            errors.append(f"{r['list_name']}:{r['x']}|{r['y']}:{type(exc).__name__}")
            continue
        if ok:
            paused.append(r)
        else:
            errors.append(f"{r['list_name']}:{r['x']}|{r['y']}:deactivate_failed")
    return paused, errors


_DEFENDER_EVIDENCE_REASONS = {
    "scout_defenders",
    "scout_losses",
    "catapult_defenders",
    "catapult_red_sword",
}


def format_player_pause_alert(
    player_id: int,
    player_name: str,
    incidents: list[dict[str, Any]],
    paused_rows: list[dict[str, Any]],
    *,
    villages_total: int | None = None,
) -> str:
    if paused_rows:
        title = "⚠️ 玩家全村暫停（目標突然出現兵力）"
    elif any(str(i.get("reason") or "") in _DEFENDER_EVIDENCE_REASONS for i in incidents):
        # No active farm-list row was paused: saying "全村暫停" would be misleading.
        title = "⚠️ 目標偵測到防兵（已鎖定，無啟用羊單列）"
    else:
        # Sword / loss evidence only: the report shows our raid lost troops, which can be passive
        # wall/residence defence with 0 defenders (live MOJJ(171) 92|-76 report 157854616:
        # 18 t1, 1 lost, defender troops 0). Do not claim defenders were detected.
        title = "⚠️ 目標出現紅黃劍／掉兵（已鎖定，無啟用羊單列）"
    lines = [title, f"玩家：{player_name or '未知'}（ID {player_id}）"]
    seen = set()
    for inc in incidents:
        k = (inc.get("trigger_x"), inc.get("trigger_y"), inc.get("reason"))
        if k in seen:
            continue
        seen.add(k)
        label = REASON_LABELS.get(str(inc.get("reason")), str(inc.get("reason")))
        lines.append(f"觸發村莊：({inc.get('trigger_x')}|{inc.get('trigger_y')})　原因：{label}")
    if villages_total is not None:
        lines.append(f"該玩家村莊數：{villages_total}")
    if paused_rows:
        lines.append(f"已暫停 {len(paused_rows)} 筆（所有非綠洲羊單）：")
        for r in paused_rows[:40]:
            lines.append(f"・{r['list_name']}（村 {r.get('owner_village_id')}）：({r['x']}|{r['y']})")
        if len(paused_rows) > 40:
            lines.append(f"…另有 {len(paused_rows) - 40} 筆")
    else:
        lines.append("目前沒有該玩家仍啟用中的非綠洲羊單列；已鎖定，之後不會重新加入或啟用。")
    lines.append("解除方式：確認安全後手動清除該玩家的鎖定紀錄。")
    return "\n".join(lines)


def _default_sender(text: str) -> Any:
    import travian  # noqa: F401  (loads .env)
    from travian.modules.telegram import send_message

    return send_message(text)


def run_player_troop_pause(
    page,
    store,
    server: str,
    *,
    farm_lists: list[dict[str, Any]] | None,
    slots: list[dict[str, Any]] | None,
    own_player_ids: set[int] | None = None,
    dry_run: bool = False,
    now: float | None = None,
    sender: Callable[[str], Any] | None = None,
    reload_live: Callable[[], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
    enforced_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Detect troop triggers, persist player lockouts, pause all villages of locked players, notify once."""
    ts = time.time() if now is None else float(now)
    summary: dict[str, Any] = {
        "triggers": 0, "new_incidents": 0, "locked_players": 0, "active_rows_found": 0,
        "paused": 0, "alerts_sent": 0, "alert_errors": 0, "errors": [], "paused_rows": [],
    }
    ensure_player_lock_schema(store)
    owners = load_owner_index(store, server)
    events = collect_troop_triggers(store, server, owners, farm_lists=farm_lists, slots=slots)
    summary["triggers"] = len(events)
    new_rows = record_trigger_incidents(store, server, events, own_player_ids=own_player_ids, now=ts)
    summary["new_incidents"] = len(new_rows)
    with store._connect() as conn:
        prior_rows = int(conn.execute(
            "SELECT COUNT(*) FROM player_troop_lockouts WHERE server = ? AND locked_at < ?", (server, ts)
        ).fetchone()[0])
    first_backfill = prior_rows == 0
    locks = active_player_locks(store, server)
    own = {int(p) for p in (own_player_ids or set())}
    locked_players = {pid for pid in locks if pid not in own}
    summary["locked_players"] = len(locked_players)
    if not locked_players or farm_lists is None or slots is None:
        return summary

    if reload_live is not None and page is not None and not dry_run:
        try:
            farm_lists, slots = reload_live()
        except Exception as exc:
            summary["errors"].append(f"reload_live:{type(exc).__name__}")
    rows = find_active_locked_rows(farm_lists, slots, owners, locked_players)
    summary["active_rows_found"] = len(rows)
    paused: list[dict[str, Any]] = []
    if enforced_rows is not None:
        paused = [r for r in enforced_rows if int(r["player_id"]) in locked_players]
    elif rows and page is not None and not dry_run:
        paused, errs = pause_rows(page, rows)
        summary["errors"].extend(errs)
    summary["paused"] = len(paused)
    summary["paused_rows"] = [
        f"{r['list_name']}@{r.get('owner_village_id')}:{r['x']}|{r['y']}:p{r['player_id']}" for r in paused
    ]

    # Persist paused rows per player and send one alert per incident.
    by_player: dict[int, list[dict[str, Any]]] = {}
    for r in paused:
        by_player.setdefault(int(r["player_id"]), []).append(r)
    send = sender or _default_sender
    with store._connect() as conn:
        incidents = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM player_troop_lockouts WHERE server = ? AND cleared_at IS NULL ORDER BY id",
                (server,),
            )
        ]
    for pid in sorted(locked_players):
        p_incs = [i for i in incidents if int(i["player_id"]) == pid]
        p_paused = by_player.get(pid, [])
        if p_paused:
            with store._connect() as conn:
                for i in p_incs:
                    prev = json.loads(i.get("paused_json") or "[]")
                    prev.extend(
                        {"list": r["list_name"], "village": r.get("owner_village_id"), "x": r["x"], "y": r["y"], "at": ts}
                        for r in p_paused
                    )
                    conn.execute(
                        "UPDATE player_troop_lockouts SET paused_json = ? WHERE id = ?",
                        (json.dumps(prev, ensure_ascii=False), int(i["id"])),
                    )
        fresh_pending = [
            i
            for i in p_incs
            if i.get("notified_at") is None and i.get("notify_status") != "silent_backfill_no_active_rows"
        ]
        # Exclude old silent-backfill rows from future fresh alerts so stale history never pollutes
        # a new incident; only fall back to them if locked rows actually reappear and get paused now.
        pending = fresh_pending or ([i for i in p_incs if i.get("notified_at") is None] if p_paused else [])
        if not pending or dry_run:
            continue
        unnotified_fresh = any(i.get("notify_status") is None for i in pending)
        retry_failed = any(_is_retryable_error(i, ts) for i in pending)
        should_send = bool(p_paused) or (unnotified_fresh and not first_backfill) or retry_failed
        if retry_failed and not unnotified_fresh and not p_paused:
            pending = [i for i in pending if _is_retryable_error(i, ts)]
        # The player was already alerted for this active lock and no new farm-list row had to be
        # paused now: a later incident on another of the player's villages is recorded silently
        # instead of sending a duplicate "玩家全村暫停" alert.
        # Any prior incident of this player that was already handled (alerted, silently
        # backfilled, deduped, or silently locked as candidate-only) counts as handled.
        pending_ids = {int(i["id"]) for i in pending}
        already_notified = any(
            int(i["id"]) not in pending_ids and str(i.get("notify_status") or "") in HANDLED_NOTIFY_STATUSES
            for i in p_incs
        )
        if should_send and not p_paused and already_notified:
            with store._connect() as conn:
                conn.executemany(
                    "UPDATE player_troop_lockouts SET notify_status = 'already_notified_player' WHERE id = ?",
                    [(int(i["id"]),) for i in pending],
                )
            summary["alerts_deduped"] = summary.get("alerts_deduped", 0) + 1
            print(
                f"dead_farm: player_pause alert suppressed (already notified) player="
                f"{p_incs[0].get('player_name') or ''}({pid}) incidents={len(pending)}",
                flush=True,
            )
            continue
        # Pure candidate discovery (scout wiped / scout_losses) on a player that had no
        # active non-oasis farm-list row paused: lock silently instead of pushing a
        # misleading "玩家全村暫停" alert with paused=0. Combat evidence on a raided
        # target (sword / catapult / scout defenders) still alerts with an accurate title.
        if (
            should_send
            and not p_paused
            and not retry_failed
            and all(str(i.get("reason") or "") == "scout_losses" for i in pending)
        ):
            with store._connect() as conn:
                conn.executemany(
                    "UPDATE player_troop_lockouts SET notify_status = 'silent_no_active_rows' WHERE id = ?",
                    [(int(i["id"]),) for i in pending],
                )
            summary["alerts_silent_candidates"] = summary.get("alerts_silent_candidates", 0) + 1
            print(
                f"dead_farm: player_pause alert skipped (candidate scout_losses, no active rows) player="
                f"{p_incs[0].get('player_name') or ''}({pid}) incidents={len(pending)}",
                flush=True,
            )
            continue
        if not should_send:
            fresh_only = [i for i in pending if i.get("notify_status") is None]
            if fresh_only:
                with store._connect() as conn:
                    conn.executemany(
                        "UPDATE player_troop_lockouts SET notify_status = 'silent_backfill_no_active_rows' "
                        "WHERE id = ?",
                        [(int(i["id"]),) for i in fresh_only],
                    )
            continue
        name = str(p_incs[0].get("player_name") or locks.get(pid, {}).get("player_name") or "")
        text = format_player_pause_alert(
            pid, name, pending, p_paused, villages_total=len(owners.villages_of(pid)) or None
        )
        try:
            send(text)
            err_type = None
            summary["alerts_sent"] += 1
        except Exception as exc:
            err_type = type(exc).__name__
            summary["alert_errors"] += 1
        status = _record_notify_result(store, pending, ts=ts, error_type=err_type)
        print(
            f"dead_farm: player_pause alert player={name}({pid}) incidents={len(pending)} paused={len(p_paused)} "
            f"status={status}",
            flush=True,
        )
    return summary



def filter_locked_sync_actions(actions, locked_coords):
    """Drop auto-dead sync actions that would re-add, move in, or re-enable a locked player's village.

    Deactivations and non-activating updates are kept. Returns (kept_actions, blocked_labels).
    """
    locked = {(int(x), int(y)) for x, y in (locked_coords or set())}
    kept, blocked = [], []
    for a in actions or []:
        xy = (int(a.x), int(a.y))
        if xy in locked and (
            a.action in ("add", "move") or (a.action == "update_troops" and bool(a.active))
        ):
            blocked.append(f"{a.action}:{a.to_list}:{a.x}|{a.y}")
            continue
        kept.append(a)
    return kept, blocked
