"""Single source of truth for which targets may be farmed, added, moved, opened or catapulted."""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ASI_ID = 19
KOALA_ID = 29

_lock = threading.RLock()
_cache: dict[str, Any] = {}
_slots: dict[tuple[str, str], dict] = {}
_lists: dict[str, str] = {}


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None and str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _tokens(v: Any) -> set[str]:
    if v is None:
        return set()
    items = v if isinstance(v, (list, tuple, set, frozenset)) else str(v).replace("，", ",").split(",")
    return {str(x).strip().upper() for x in items if str(x).strip()}


def _bool(v: Any, default: bool = True) -> bool:
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off", "否")
    return bool(v)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = "allowed"
    detail: str = ""
    disposition: str = "keep"  # keep | delete | observation
    catapult: bool = True

    @property
    def blocked(self) -> bool:
        return not self.allowed


@dataclass
class TargetAdmissionPolicy:
    owners: dict[int, dict] = field(default_factory=dict)
    locked: set[int] = field(default_factory=set)
    own_alliances: set[int] = field(default_factory=lambda: {ASI_ID})
    own_players: set[int] = field(default_factory=set)
    excluded_alliances: set[str] = field(default_factory=set)
    excluded_players: set[str] = field(default_factory=set)
    catapult_excluded: set[str] = field(default_factory=set)
    exclude_natars: bool = True
    observe_players: set[str] = field(default_factory=set)
    conquered_active: set[int] = field(default_factory=set)
    conquered_active_xy: set[tuple[int, int]] = field(default_factory=set)
    by_xy: dict[tuple[int, int], dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for o in self.owners.values():
            x, y = _int(o.get("x")), _int(o.get("y"))
            if x is not None and y is not None:
                self.by_xy[(x, y)] = o

    def owner(self, x: Any = None, y: Any = None, target_id: Any = None) -> dict | None:
        xi, yi = _int(x), _int(y)
        exact = self.owners.get(_int(target_id) or -1)
        if exact is not None and (xi is None or yi is None or exact.get("x") is None
                                  or (_int(exact.get("x")), _int(exact.get("y"))) == (xi, yi)):
            return exact
        if xi is not None and yi is not None and (xi, yi) in self.by_xy:
            return self.by_xy[(xi, yi)]
        tid = _int(target_id)
        return self.owners.get(tid) if tid else None

    def decide(self, x: Any = None, y: Any = None, target_id: Any = None, *,
               owner: dict | None = None, name: Any = "", operation: str = "keep") -> Decision:
        o = owner if owner is not None else self.owner(x, y, target_id)
        o = o or {}
        pid = _int(o.get("player_id"))
        aid = _int(o.get("alliance_id"))
        pname = str(o.get("player_name") or "").strip()
        aname = str(o.get("alliance_name") or "").strip().upper()
        detail = f"[{aname or '-'}] {pname or '-'} (pid={pid if pid is not None else '-'})"

        def deny(reason: str, disposition: str = "delete") -> Decision:
            return Decision(False, reason, f"{detail}; operation={operation}", disposition, False)

        if (aid is not None and (aid == ASI_ID or aid in self.own_alliances)) or aname == "ASI" \
                or (pid is not None and pid in self.own_players):
            return deny("own_alliance_asi")

        if o:
            natar = pid == 1 or pname.lower() in ("natars", "natar")
            if not natar and o.get("owner_source") != "report" and not pname and pid is None:
                natar = _int(o.get("tribe_id")) == 5
        else:
            low = str(name or "").strip().lower()
            natar = low.startswith("natars") or "納塔" in low or "纳塔" in low
        if natar:
            if self.exclude_natars:
                return deny("natars_excluded")
            # Natars are never subject to a player-wide lock; each village is handled on its own.
        elif pid is not None and pid in self.locked:
            if str(pid) in self.observe_players or pname.upper() in self.observe_players:
                return deny("living_player_observation", "observation")
            return deny("living_player_locked")

        if (aid is not None and str(aid) in self.excluded_alliances) or (aname and aname in self.excluded_alliances):
            return deny("excluded_alliance")
        if (pid is not None and str(pid) in self.excluded_players) or (pname and pname.upper() in self.excluded_players):
            return deny("excluded_player")

        vid_eff = _int(o.get("village_id")) or _int(target_id)
        xi_eff = _int(x) if x is not None else _int(o.get("x"))
        yi_eff = _int(y) if y is not None else _int(o.get("y"))
        if (vid_eff is not None and vid_eff in self.conquered_active) or (
            xi_eff is not None and yi_eff is not None and (xi_eff, yi_eff) in self.conquered_active_xy
        ):
            return deny("conquered_active_owner")

        koala = aid == KOALA_ID or aname == "KOALA"
        no_cata = koala or (aid is not None and str(aid) in self.catapult_excluded) or bool(aname and aname in self.catapult_excluded)
        if operation == "catapult" and no_cata:
            return Decision(False, "catapult_forbidden", f"{detail}; operation=catapult", "keep", False)
        return Decision(True, "allowed", detail, "keep", not no_cata)

    def slot(self, sl: dict, operation: str = "keep") -> Decision:
        return self.decide(sl.get("x"), sl.get("y"), sl.get("target_id"),
                           name=sl.get("target_name") or sl.get("player_name") or "", operation=operation)

    def sword_releases(self, db, server, targets, sword_locked, live_sword, raid_summary, clean_released, ts) -> list[str]:
        released = []
        for t in targets:
            tvid = int(t["village_id"])
            if tvid in sword_locked:
                continue
            if not str(t.get("fail_reason") or "").startswith(("raid_red_sword", "raid_yellow_sword")):
                continue
            if not self.release_allowed(t):
                continue
            live_c = live_sword.get(tvid)
            latest = (raid_summary.get(tvid) or {}).get("latest_sword")
            if live_c == "green" or (live_c is None and latest == "green") or tvid in clean_released:
                db.update_target(
                    server, tvid, state="scouted_ready", fail_reason=None, has_defenders=0,
                    next_scout_after=None if tvid in clean_released else t.get("next_scout_after"),
                    updated_at=ts,
                )
                released.append(f"{t['x']}|{t['y']}")
        return released

    def release_allowed(self, target: dict) -> bool:
        """A later green report may clear a sword lock only for a target this policy admits."""
        return not self.decide(target.get("x"), target.get("y"), target.get("village_id"),
                               owner=self.owner(target.get("x"), target.get("y"), target.get("village_id")) or target,
                               operation="open").blocked


def default_db() -> Path:
    from travian.modules import dead_farm_map
    return Path(dead_farm_map.DEFAULT_DB_PATH)



def _detect_conquered_active(
    conn: sqlite3.Connection,
    server: str,
    owners: dict[int, dict],
    dft_players: dict[int, int],
    *,
    inactive_days: int = 3,
    require_player_inactive: bool = True,
) -> tuple[set[int], set[tuple[int, int]]]:
    """Identify villages whose owner changed (conquered) and whose new owner is NOT dead/inactive.

    A conquered village stays blocked regardless of alliance (KOALA included) until the new
    owner satisfies the existing inactive/dead criteria across >= inactive_days map.sql snapshots:
      - same player_id on the village for all snapshots in the latest inactive_days window
      - constant village population across the window
      - constant total player population across the window (when require_player_inactive=True)
    """
    needed = max(2, int(inactive_days))
    dates = [
        str(r[0]) for r in conn.execute(
            "SELECT DISTINCT snapshot_date FROM village_snapshots WHERE server=? ORDER BY snapshot_date ASC",
            (server,),
        ).fetchall()
    ]
    if not dates:
        return set(), set()
    latest_date = dates[-1]

    # 1. Villages whose player_id changed across map.sql snapshots.
    conquered_vids: set[int] = {
        int(r[0]) for r in conn.execute(
            "SELECT village_id FROM village_snapshots WHERE server=? GROUP BY village_id HAVING COUNT(DISTINCT player_id) > 1",
            (server,),
        ).fetchall()
    }

    # Latest snapshot owner per village for comparison against report overlay & dead_farm_targets.
    latest_snap_pid: dict[int, int] = {}
    for vid, pid in conn.execute(
        "SELECT village_id, player_id FROM village_snapshots WHERE server=? AND snapshot_date=?",
        (server, latest_date),
    ).fetchall():
        if pid is not None:
            latest_snap_pid[int(vid)] = int(pid)

    # 2. Villages whose effective owner (from newer raid report) differs from latest snapshot,
    #    or differs from the player_id recorded in dead_farm_targets.
    for vid, o in owners.items():
        cur_pid = _int(o.get("player_id"))
        if cur_pid is None or cur_pid == 1:
            continue
        snap_pid = latest_snap_pid.get(vid)
        if snap_pid is not None and snap_pid != cur_pid:
            conquered_vids.add(vid)
        elif vid in dft_players and dft_players[vid] != cur_pid:
            conquered_vids.add(vid)

    if not conquered_vids:
        return set(), set()

    # Determine which conquered villages now qualify as dead under the new owner.
    qualified_dead: set[int] = set()
    if len(dates) >= needed:
        window_dates = dates[-needed:]
        placeholders = ",".join("?" for _ in window_dates)
        v_placeholders = ",".join("?" for _ in conquered_vids)
        v_hist: dict[int, dict[str, tuple[int, int]]] = {}
        candidate_pids: set[int] = set()
        for snap_date, vid, pid, pop in conn.execute(
            f"""
            SELECT snapshot_date, village_id, player_id, population
            FROM village_snapshots
            WHERE server=? AND snapshot_date IN ({placeholders}) AND village_id IN ({v_placeholders})
            """,
            [server, *window_dates, *sorted(conquered_vids)],
        ).fetchall():
            vid_i = int(vid)
            pid_i = int(pid)
            v_hist.setdefault(vid_i, {})[str(snap_date)] = (pid_i, int(pop))
            if str(snap_date) == latest_date:
                candidate_pids.add(pid_i)

        player_date_pop: dict[int, dict[str, int]] = {}
        if require_player_inactive and candidate_pids:
            p_placeholders = ",".join("?" for _ in candidate_pids)
            for snap_date, pid, total_pop in conn.execute(
                f"""
                SELECT snapshot_date, player_id, SUM(population)
                FROM village_snapshots
                WHERE server=? AND snapshot_date IN ({placeholders}) AND player_id IN ({p_placeholders})
                GROUP BY snapshot_date, player_id
                """,
                [server, *window_dates, *sorted(candidate_pids)],
            ).fetchall():
                player_date_pop.setdefault(int(pid), {})[str(snap_date)] = int(total_pop)

        for vid in conquered_vids:
            o = owners.get(vid) or {}
            cur_pid = _int(o.get("player_id"))
            if cur_pid is None or cur_pid == 1:
                continue
            # If effective owner came from a newer report than latest snapshot and differs from snapshot, not dead.
            if latest_snap_pid.get(vid) != cur_pid:
                continue
            hist = v_hist.get(vid) or {}
            if len(hist) < needed:
                continue
            pids = {hist[d][0] for d in window_dates if d in hist}
            pops = {hist[d][1] for d in window_dates if d in hist}
            if pids != {cur_pid} or len(pops) != 1:
                continue
            if require_player_inactive:
                ph = player_date_pop.get(cur_pid) or {}
                if len(ph) < needed or len({ph[d] for d in window_dates if d in ph}) != 1:
                    continue
            qualified_dead.add(vid)

    blocked_vids: set[int] = set()
    blocked_xy: set[tuple[int, int]] = set()
    for vid in conquered_vids:
        if vid in qualified_dead:
            continue
        o = owners.get(vid) or {}
        cur_pid = _int(o.get("player_id"))
        if cur_pid is None or cur_pid == 1:
            # Natars ownership is governed by exclude_natars, not conquered_active.
            continue
        blocked_vids.add(vid)
        x, y = _int(o.get("x")), _int(o.get("y"))
        if x is not None and y is not None:
            blocked_xy.add((x, y))
    return blocked_vids, blocked_xy


def load_policy(db_path=None, server: str | None = None, config: dict | None = None,
                own_village_ids=()) -> TargetAdmissionPolicy:
    from travian.config import SERVER
    from travian.modules.farm_owner_reports import effective_owners

    server = str(server or SERVER).rstrip("/")
    path = Path(db_path) if db_path is not None else default_db()
    if config is None:
        try:
            from travian.store import load
            config = load() or {}
        except Exception:
            config = {}
    params = ((config.get("params") or {}).get("dead_farm") or {})
    p = TargetAdmissionPolicy(
        exclude_natars=_bool(params.get("exclude_natars"), True),
        excluded_alliances=_tokens(params.get("excluded_alliances")) | _tokens(params.get("exclude_alliances")),
        excluded_players=_tokens(params.get("excluded_players")) | _tokens(params.get("exclude_players")),
        catapult_excluded=_tokens(params.get("catapult_excluded_alliances")),
        observe_players=_tokens(params.get("observe_locked_players")),
    )
    for k, v in (params.get("alliance_policies") or {}).items():
        if isinstance(v, dict):
            if v.get("raid") is False:
                p.excluded_alliances.add(str(k).strip().upper())
            if v.get("catapult") is False:
                p.catapult_excluded.add(str(k).strip().upper())
    if not path.exists():
        return p
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "player_troop_lockouts" in tables:
            p.locked = {int(r[0]) for r in conn.execute(
                "SELECT DISTINCT player_id FROM player_troop_lockouts WHERE server=? AND cleared_at IS NULL",
                (server,))}
        if "village_snapshots" in tables:
            p.owners = effective_owners(path, server)
        dft_players: dict[int, int] = {}
        if "dead_farm_targets" in tables:
            conn.row_factory = sqlite3.Row
            for r in conn.execute(
                "SELECT village_id,x,y,player_id,player_name,alliance_id,alliance_name,tribe_id "
                "FROM dead_farm_targets WHERE server=?", (server,)):
                vid = int(r["village_id"])
                if r["player_id"] is not None:
                    dft_players[vid] = int(r["player_id"])
                if vid not in p.owners and r["player_id"] is not None:
                    p.owners[vid] = dict(r, owner_source="target")
            conn.row_factory = None
        if "village_snapshots" in tables:
            needed_days = max(2, int(params.get("inactive_days") or 3))
            require_player_inactive = _bool(params.get("require_player_inactive"), True)
            ca_vids, ca_xy = _detect_conquered_active(
                conn, server, p.owners, dft_players,
                inactive_days=needed_days,
                require_player_inactive=require_player_inactive,
            )
            p.conquered_active = ca_vids
            p.conquered_active_xy = ca_xy
    finally:
        conn.close()
    p.__post_init__()
    own_vids = {int(v) for v in own_village_ids or () if _int(v) is not None}
    patrol = (((config.get("automations") or {}).get("farm_list") or {}).get("patrol") or {})
    own_vids |= {int(k) for k in (patrol.get("villages") or {}) if str(k).isdigit()}
    for v in own_vids:
        o = p.owners.get(v)
        if o and _int(o.get("player_id")) not in (None, 0, 1, 2):
            p.own_players.add(int(o["player_id"]))
    for o in p.owners.values():
        if _int(o.get("player_id")) in p.own_players and _int(o.get("alliance_id")):
            p.own_alliances.add(int(o["alliance_id"]))
    # Locking ourselves is meaningless; own villages are already denied above.
    return p


def current(force: bool = False) -> TargetAdmissionPolicy | None:
    """Cached policy for low-level write gates. Reloads at most every 2 seconds."""
    path = default_db()
    if not path.exists():
        return None
    with _lock:
        now = time.monotonic()
        if not force and _cache.get("path") == str(path) and now - _cache.get("at", 0) < 2.0:
            return _cache.get("policy")
        try:
            pol = load_policy(path)
        except (sqlite3.Error, OSError) as exc:
            print(f"farm admission policy load failed: {type(exc).__name__}: {exc}", flush=True)
            return _cache.get("policy")
        _cache.update(path=str(path), at=now, policy=pol)
        return pol


def invalidate() -> None:
    with _lock:
        _cache.clear()


def remember(lists, slots) -> None:
    with _lock:
        for fl in lists or []:
            if fl.get("id") is not None:
                _lists[str(fl["id"])] = str(fl.get("name") or "").strip()
        for sl in slots or []:
            if sl.get("list_id") is not None and sl.get("slot_id") is not None:
                _slots[(str(sl["list_id"]), str(sl["slot_id"]))] = {
                    k: sl.get(k) for k in ("x", "y", "target_id", "target_name", "player_name", "target_type", "is_oasis")
                }


def _page_slot(page, list_id, slot_id) -> dict | None:
    cached = _slots.get((str(list_id), str(slot_id)))
    if cached is not None and cached.get("x") is not None:
        return cached
    try:
        data = page.evaluate(
            """([lid, sid]) => {
              const script=[...document.scripts].map(n=>n.textContent||"").find(t=>t.includes('"farmLists"'));
              if(!script) return null;
              const m="viewData: ", st=script.indexOf(m); if(st<0) return null;
              let depth=0,end=st+m.length;
              for(let i=end;i<script.length;i++){
                if(script[i]==="{")depth++;
                else if(script[i]==="}"&&--depth===0){end=i+1;break;}
              }
              try{
                const d=JSON.parse(script.slice(st+m.length,end));
                for(const f of (d.ownPlayer&&d.ownPlayer.farmLists)||[]){
                  if(String(f.id)!==String(lid))continue;
                  for(const s of f.slots||f.targets||[]){
                    if(String(s.id)===String(sid)){
                      const t=s.target||{};
                      return {x:t.x,y:t.y,target_id:t.id,target_name:t.name||"",target_type:String(t.type??"")};
                    }
                  }
                }
              }catch(e){}
              return null;
            }""",
            [str(list_id), str(slot_id)],
        )
        if isinstance(data, dict) and data.get("x") is not None:
            return data
    except Exception:
        pass
    return cached


def write_decision(page, x, y, *, operation: str, list_id=None, list_name: str | None = None,
                   target_id=None, name: str = "") -> Decision:
    pol = current()
    if pol is None:
        return Decision(True)
    d = pol.decide(x, y, target_id, name=name, operation=operation)
    if d.reason == "living_player_observation" and operation in ("add", "move"):
        lname = list_name if list_name is not None else _lists.get(str(list_id), "")
        if str(lname).strip() == "觀察":
            return Decision(True, d.reason, d.detail, "observation", False)
    if d.blocked:
        print(f"farm admission denied {operation} {x}|{y}"
              + (f" list={list_id}" if list_id is not None else "")
              + f" reason={d.reason} {d.detail}", flush=True)
    return d


def slot_write_allowed(page, list_id, slot_id, operation: str = "open") -> bool:
    pol = current()
    if pol is None:
        return True
    if not pol.owners:
        return True
    sl = _page_slot(page, list_id, slot_id)
    if not sl:
        return True
    return write_decision(page, sl.get("x"), sl.get("y"), operation=operation, list_id=list_id,
                          target_id=sl.get("target_id"), name=str(sl.get("target_name") or "")).allowed


def non_oasis_lists(lists: list[dict], slots: list[dict], kinds: dict | None = None) -> dict[int, dict]:
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list
    disabled = disabled_farm_list_ids(lists)
    rows: dict[str, list[dict]] = {}
    for s in slots or []:
        rows.setdefault(str(s.get("list_id")), []).append(s)
    out = {}
    for fl in lists or []:
        lid = _int(fl.get("id"))
        if lid is None or str(lid) in disabled:
            continue
        rs = rows.get(str(lid), [])
        if not is_holding_list_name(fl.get("name")) and (
            (kinds[str(lid)] == "oasis") if (kinds and str(lid) in kinds) else is_oasis_list(fl, rs)
        ):
            continue
        out[lid] = fl
    return out


def plan_existing(policy: TargetAdmissionPolicy, lists: list[dict], slots: list[dict],
                  kinds: dict | None = None) -> list[dict]:
    """Re-evaluate every row, active or not, on every enabled non-oasis list."""
    managed = non_oasis_lists(lists, slots, kinds)
    out = []
    for sl in slots or []:
        lid = _int(sl.get("list_id"))
        if lid not in managed or sl.get("slot_id") is None or sl.get("x") is None or sl.get("y") is None:
            continue
        active = bool(sl.get("active"))
        d = policy.slot(sl, "keep" if active else "open")
        if not d.blocked:
            continue
        fl = managed[lid]
        out.append({
            "list_id": lid, "slot_id": sl["slot_id"], "list_name": str(fl.get("name") or lid).strip(),
            "source_village_id": _int(fl.get("village_id")),
            "source_village": str(fl.get("village") or ""),
            "x": int(sl["x"]), "y": int(sl["y"]), "target_id": _int(sl.get("target_id")) or 0,
            "active": active, "running": _int(sl.get("running")) or 0, "slot": sl,
            "disposition": d.disposition, "reason": d.reason, "detail": d.detail,
        })
    return out


def enforce(page, lists: list[dict], slots: list[dict], kinds: dict | None = None,
            state: dict | None = None) -> dict:
    """Apply admission to existing rows through the Playwright UI and mutate the in-memory slots."""
    from travian.config import SERVER
    from travian.modules import farm_disposition as fd
    from travian.modules.farm_rules import row_key

    stopped_locked: list[dict] = []
    summary = {"deleted": [], "deactivated": [], "moved": [], "waiting": 0,
               "skipped_disabled": 0, "errors": []}
    path = default_db()
    if not path.exists() or page is None:
        return summary
    server = str(SERVER).rstrip("/")
    remember(lists, slots)
    own = [int(fl["village_id"]) for fl in lists or [] if _int(fl.get("village_id")) is not None]
    policy = load_policy(path, server, own_village_ids=own)
    with _lock:
        _cache.update(path=str(path), at=time.monotonic(), policy=policy)
    plan = plan_existing(policy, lists, slots, kinds)
    from travian.modules.farm_rules import disabled_farm_list_ids
    disabled = disabled_farm_list_ids(lists)
    for sl in slots or []:
        if str(sl.get("list_id")) in disabled and policy.slot(sl).blocked:
            summary["skipped_disabled"] += 1
    plan.sort(key=lambda d: 0 if d["reason"] in (
        "living_player_locked", "own_alliance_asi", "living_player_observation") else 1)

    def record(d: dict, disposition: str | None = None) -> None:
        now = time.time()
        with fd._conn(path) as conn:
            if disposition == "removed":
                conn.execute("DELETE FROM farm_row_disposition WHERE server=? AND list_id=? AND slot_id=?",
                             (server, int(d["list_id"]), int(d["slot_id"])))
                return
            conn.execute(
                """INSERT INTO farm_row_disposition
                (server,list_id,slot_id,list_name,source_village_id,source_village,x,y,target_id,active,running,
                 disposition,reason,detail,first_seen,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(server,list_id,slot_id) DO UPDATE SET
                 active=excluded.active,running=excluded.running,disposition=excluded.disposition,
                 reason=excluded.reason,detail=excluded.detail,updated_at=excluded.updated_at""",
                (server, d["list_id"], int(d["slot_id"]), d["list_name"], d["source_village_id"],
                 d["source_village"], d["x"], d["y"], d["target_id"], int(bool(d["slot"].get("active"))),
                 d["running"], disposition or d["disposition"], d["reason"], d["detail"], now, now))

    def label(d):
        return f"{d['list_name']}#{d['list_id']} {d['x']}|{d['y']}"

    # First stop every violating active row; only then delete rows whose waves have landed.
    for phase in ("stop", "remove"):
        for d in plan:
            sl = d["slot"]
            lid, sid = d["list_id"], d["slot_id"]
            try:
                if phase == "stop":
                    record(d)
                    if not sl.get("active"):
                        continue
                    if fd._ensure_off(page, lid, sid):
                        sl["active"] = False
                        if "active_state" in sl:
                            sl["active_state"] = "off"
                        if state is not None:
                            key = row_key(sl)
                            state.setdefault("closed", {})[key] = {"reason": d["reason"], "at": time.time()}
                            for bucket in ("follow_after", "open_pending", "close_retry", "reopen_after", "grace"):
                                if isinstance(state.get(bucket), dict):
                                    state[bucket].pop(key, None)
                        record(d)
                        summary["deactivated"].append(f"{label(d)} ({d['reason']})")
                        owner = policy.owner(d["x"], d["y"], d["target_id"]) or {}
                        if d["reason"] in ("living_player_locked", "living_player_observation") and owner.get("player_id"):
                            stopped_locked.append({
                                "list_id": lid, "list_name": d["list_name"],
                                "owner_village_id": d["source_village_id"], "slot_id": sid,
                                "x": d["x"], "y": d["y"], "player_id": int(owner["player_id"]),
                                "player_name": str(owner.get("player_name") or ""),
                                "target_village_id": d["target_id"],
                            })
                        print(f"farm admission deactivated {label(d)} reason={d['reason']} {d['detail']}", flush=True)
                    else:
                        summary["errors"].append(f"deactivate:{label(d)}")
                    continue

                if sl.get("active"):
                    continue
                already_observed = d["disposition"] == "observation" and d["list_name"] == fd.OBSERVATION_LIST_NAME
                if already_observed:
                    continue
                if fd.running_attacks(sl):
                    summary["waiting"] += 1
                    continue
                if d["disposition"] == "observation":
                    svid = d["source_village_id"]
                    if svid is None:
                        summary["errors"].append(f"observation_no_village:{label(d)}")
                        continue
                    obs = next((f for f in lists if f.get("name") == fd.OBSERVATION_LIST_NAME
                                and _int(f.get("village_id")) == svid), None)
                    if obs is None:
                        if not fd._create_observation_list(page, svid):
                            summary["errors"].append(f"create_observation:{label(d)}")
                            continue
                        fresh_lists, _ = fd._read_lists(page)
                        obs = next((f for f in fresh_lists if f.get("name") == fd.OBSERVATION_LIST_NAME
                                    and _int(f.get("village_id")) == svid), None)
                        if obs is None:
                            summary["errors"].append(f"create_observation:{label(d)}")
                            continue
                        lists.append(obs)
                        remember([obs], [])
                    oid = int(obs["id"])
                    present = any(_int(s.get("list_id")) == oid and _int(s.get("x")) == d["x"]
                                  and _int(s.get("y")) == d["y"] for s in slots)
                    if not present and not fd._add_row(page, oid, d["x"], d["y"], sl.get("troops") or {}):
                        summary["errors"].append(f"add_observation:{label(d)}")
                        continue
                if fd._delete(page, lid, sid):
                    sl["admission_deleted"] = True
                    sl["active"] = False
                    record(d, "removed")
                    kind = "moved" if d["disposition"] == "observation" else "deleted"
                    summary[kind].append(f"{label(d)} ({d['reason']})")
                    print(f"farm admission {kind} {label(d)} reason={d['reason']} {d['detail']}", flush=True)
                else:
                    summary["errors"].append(f"delete:{label(d)}")
            except Exception as exc:
                summary["errors"].append(f"{label(d)}:{type(exc).__name__}")
                print(f"farm admission failed {label(d)}: {type(exc).__name__}: {exc}", flush=True)
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            pending_notice = "player_troop_lockouts" in tables and conn.execute(
                "SELECT 1 FROM player_troop_lockouts WHERE server=? AND cleared_at IS NULL "
                "AND notified_at IS NULL AND notify_status IS NULL LIMIT 1", (server,)
            ).fetchone()
        finally:
            conn.close()
        if pending_notice or stopped_locked:
            from travian.modules.dead_farm_map import DeadFarmStore
            from travian.modules.dead_farm_player_pause import run_player_troop_pause
            before = []
            stopped_ids = {(str(r["list_id"]), str(r["slot_id"])) for r in stopped_locked}
            for sl in slots:
                if (str(sl.get("list_id")), str(sl.get("slot_id"))) not in stopped_ids:
                    before.append(sl)
            run_player_troop_pause(
                page, DeadFarmStore(path), server, farm_lists=lists, slots=before,
                own_player_ids=set(policy.own_players), now=time.time(),
                enforced_rows=stopped_locked,
            )
    except Exception as exc:
        print(f"farm admission notification failed: {type(exc).__name__}: {exc}", flush=True)
    slots[:] = [s for s in slots if not s.get("admission_deleted")]
    print(
        f"farm admission checked={len(slots)} blocked={len(plan)} deleted={len(summary['deleted'])} "
        f"deactivated={len(summary['deactivated'])} moved={len(summary['moved'])} "
        f"waiting_inflight={summary['waiting']} "
        f"disabled_village={summary['skipped_disabled']} errors={summary['errors'][:4]}",
        flush=True,
    )
    return summary


def candidate_decision(target: dict, operation: str = "add", db_path=None, server: str | None = None) -> Decision:
    """Admission of a stored candidate: current map owner wins over the candidate's older fields."""
    if db_path is not None and Path(db_path) != default_db():
        policy = load_policy(db_path, server)
    else:
        policy = current()
    if policy is None:
        policy = TargetAdmissionPolicy()
    owner = policy.owner(target.get("x"), target.get("y"), target.get("village_id") or target.get("target_id"))
    return policy.decide(target.get("x"), target.get("y"), target.get("village_id") or target.get("target_id"),
                         owner=owner or target, name=target.get("player_name") or "", operation=operation)
