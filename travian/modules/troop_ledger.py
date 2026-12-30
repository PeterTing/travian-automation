"""Per-village troop allocation ledger and persistent actual dispatch records."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DB_PATH = ROOT / "data" / "troop_ledger.sqlite3"
_lock = threading.RLock()

# A village with oasis lists always keeps this share of each raiding unit for its oases,
# even when no current oasis row uses that unit yet.
OASIS_MIN_SHARE = 0.25
OASIS_ALTERNATE_SHARE = 0.10
MIN_TRIM_FACTOR = 0.50
RETENTION_SECONDS = 7 * 86400


def clean(troops: dict | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(troops, dict):
        return out
    for k, v in troops.items():
        try:
            n = int(v or 0)
        except (TypeError, ValueError):
            continue
        if n > 0:
            out[str(k)] = n
    return out


@contextmanager
def connect():
    with _lock:
        path = Path(DB_PATH)
        path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(path), timeout=15)
        c.row_factory = sqlite3.Row
        try:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS dispatches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    village_id INTEGER NOT NULL,
                    list_id INTEGER,
                    slot_id TEXT,
                    row_key TEXT,
                    kind TEXT NOT NULL,
                    troops_json TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    return_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS dispatches_return ON dispatches(return_at);
                CREATE TABLE IF NOT EXISTS troop_writes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    village_id INTEGER,
                    list_id INTEGER,
                    slot_id TEXT,
                    x INTEGER,
                    y INTEGER,
                    operation TEXT NOT NULL,
                    before_json TEXT,
                    requested_json TEXT NOT NULL,
                    after_json TEXT,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS village_snapshots (
                    village_id INTEGER PRIMARY KEY,
                    total_json TEXT NOT NULL,
                    home_json TEXT NOT NULL,
                    tribe INTEGER,
                    fetched_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS farm_list_sources (
                    list_id TEXT PRIMARY KEY,
                    village_id INTEGER NOT NULL,
                    name TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS allocations (
                    village_id INTEGER PRIMARY KEY,
                    allocation_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
            """)
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()


def save_snapshot(snapshot) -> None:
    if snapshot is None or not snapshot.total:
        return
    with connect() as c:
        for vid, total in snapshot.total.items():
            c.execute(
                """INSERT INTO village_snapshots(village_id,total_json,home_json,tribe,fetched_at)
                   VALUES (?,?,?,?,?) ON CONFLICT(village_id) DO UPDATE SET
                   total_json=excluded.total_json,home_json=excluded.home_json,
                   tribe=COALESCE(excluded.tribe,village_snapshots.tribe),fetched_at=excluded.fetched_at""",
                (int(vid), json.dumps(clean(total)), json.dumps(clean(snapshot.home.get(vid) or {})),
                 snapshot.tribes.get(vid), float(snapshot.fetched_at or time.time())),
            )


def village_supply(village_id: int | None) -> dict | None:
    if village_id is None:
        return None
    with connect() as c:
        r = c.execute("SELECT * FROM village_snapshots WHERE village_id=?", (int(village_id),)).fetchone()
        a = c.execute("SELECT allocation_json FROM allocations WHERE village_id=?", (int(village_id),)).fetchone()
    if r is None:
        return None
    return {
        "total": json.loads(r["total_json"]),
        "home": json.loads(r["home_json"]),
        "tribe": r["tribe"],
        "fetched_at": float(r["fetched_at"]),
        "allocation": json.loads(a["allocation_json"]) if a else {},
    }


def record_dispatches(entries: list[dict], now: float | None = None) -> int:
    now = time.time() if now is None else float(now)
    n = 0
    with connect() as c:
        for e in entries:
            troops = clean(e.get("troops"))
            if not troops or e.get("village_id") is None:
                continue
            sent = float(e.get("sent_at") or now)
            ret = float(e.get("return_at") or (sent + 3600))
            c.execute(
                """INSERT INTO dispatches(village_id,list_id,slot_id,row_key,kind,troops_json,sent_at,return_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (int(e["village_id"]), None if e.get("list_id") is None else int(e["list_id"]),
                 None if e.get("slot_id") is None else str(e["slot_id"]), str(e.get("row_key") or ""),
                 str(e.get("kind") or "non"), json.dumps(troops), sent, ret),
            )
            n += 1
        c.execute("DELETE FROM dispatches WHERE return_at < ?", (now - RETENTION_SECONDS,))
    return n


def inflight(now: float | None = None) -> dict[int, dict[str, dict[str, int]]]:
    """Actual troops still away: village -> kind(oasis/non/clear) -> unit -> count."""
    now = time.time() if now is None else float(now)
    out: dict[int, dict[str, dict[str, int]]] = {}
    with connect() as c:
        rows = c.execute(
            "SELECT village_id,kind,troops_json FROM dispatches WHERE sent_at<=? AND return_at>?",
            (now + 60, now),
        ).fetchall()
    for r in rows:
        bag = out.setdefault(int(r["village_id"]), {}).setdefault(str(r["kind"]), {})
        for u, n in json.loads(r["troops_json"]).items():
            bag[u] = bag.get(u, 0) + int(n)
    return out


def raiding_unit(tribe, unit: str) -> bool:
    if str(unit) in ("t7", "t8", "t9", "t10", "t11"):
        return False
    try:
        from travian.modules.dead_farm_combat import is_raiding_unit
        if tribe:
            return bool(is_raiding_unit(int(tribe), str(unit)))
    except Exception:
        pass
    return str(unit) in ("t1", "t2", "t3", "t4", "t5", "t6")


def replacement_troops(troops: dict, total: dict, home: dict | None = None, tribe=None,
                       preferred: dict | None = None) -> dict[str, int]:
    """Keep valid units; replace units absent in the source village and cap counts at its total."""
    total = clean(total)
    want = clean(troops)
    if not total:
        return {}
    candidates = [u for u in total if raiding_unit(tribe, u)]
    if not candidates:
        return {}
    pref = preferred or {}

    def score(u: str):
        carry, speed = 1.0, 1.0
        try:
            from travian.modules.dead_farm_combat import get_unit_stats
            st = (get_unit_stats(int(tribe), u) if tribe else None) or {}
            carry = float(st.get("carry") or 1)
        except Exception:
            pass
        try:
            from travian.modules.patrol import UNIT_FIELDS_PER_HOUR
            speed = float((UNIT_FIELDS_PER_HOUR.get(tribe) or {}).get(u) or 1)
        except Exception:
            pass
        return (int(pref.get(u, 0)), carry * speed * min(total.get(u, 0), 100), total.get(u, 0), u)

    out: dict[str, int] = {}
    missing = 0
    for u, n in want.items():
        if total.get(u, 0) > 0:
            out[u] = out.get(u, 0) + min(n, total[u])
        else:
            missing += n
    if missing or not want:
        # Prefer a unit already present and valid on this row only if it is a raiding unit.
        pick = max(candidates, key=score)
        size = missing or 1
        out[pick] = min(total[pick], out.get(pick, 0) + size)
    return clean(out)


def distance_of(slot: dict) -> float:
    try:
        return float(slot.get("distance"))
    except (TypeError, ValueError):
        return float("inf")


@dataclass
class VillageLedger:
    village_id: int
    total: dict[str, int]
    home: dict[str, int]
    oasis_budget: dict[str, int] = field(default_factory=dict)
    non_oasis_budget: dict[str, int] = field(default_factory=dict)
    oasis_need: dict[str, int] = field(default_factory=dict)
    non_oasis_need: dict[str, int] = field(default_factory=dict)
    inflight: dict[str, dict[str, int]] = field(default_factory=dict)
    trimmed: list[tuple[dict, dict[str, int]]] = field(default_factory=list)
    row_caps: dict[str, dict[str, int]] = field(default_factory=dict)
    pressured: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "total": self.total, "home": self.home,
            "oasis_budget": self.oasis_budget, "non_oasis_budget": self.non_oasis_budget,
            "oasis_need": self.oasis_need, "non_oasis_need": self.non_oasis_need,
            "inflight": self.inflight, "trim": len(self.trimmed),
            "row_caps": self.row_caps, "pressured": self.pressured,
        }


def remember_sources(lists: list[dict]) -> None:
    with connect() as c:
        for f in lists or []:
            if isinstance(f, dict) and f.get("id") is not None and f.get("village_id") is not None:
                c.execute(
                    """INSERT INTO farm_list_sources(list_id,village_id,name) VALUES (?,?,?)
                       ON CONFLICT(list_id) DO UPDATE SET village_id=excluded.village_id,name=excluded.name""",
                    (str(f["id"]), int(f["village_id"]), str(f.get("name") or "")),
                )


def list_village(list_id) -> int | None:
    with connect() as c:
        r = c.execute("SELECT village_id FROM farm_list_sources WHERE list_id=?", (str(list_id),)).fetchone()
    return int(r["village_id"]) if r else None


def remembered_row(list_id, slot_id=None, x=None, y=None) -> dict | None:
    return None



def _attack_floor(tribe, unit: str) -> int:
    """Shared attack floor: units with attack < 60 are never planned below 2."""
    try:
        from travian.modules.dead_farm_combat import min_troops_for_unit
        if not tribe:
            return 1
        return max(1, int(min_troops_for_unit(int(tribe), str(unit)) or 1))
    except Exception:
        return 1


def build_ledgers(
    snapshot,
    lists: list[dict],
    slots: list[dict],
    kinds: dict,
    state: dict,
    *,
    now: float | None = None,
    world_speed: float = 1.0,
    patrol_villages: dict | None = None,
    dispatch_data: dict | None = None,
    previous: dict | None = None,
) -> dict[int, VillageLedger]:
    """One allocation per source village. Oasis has priority; both sides use steady-state need."""
    from travian.modules.farm_rules import (
        PLAN_GAP_SECONDS, disabled_farm_list_ids, row_key, row_plan_need,
        speed_inputs, steady_troop_need,
    )
    now = time.time() if now is None else float(now)
    gap = float(PLAN_GAP_SECONDS)
    disabled = {str(x) for x in disabled_farm_list_ids(lists)}
    meta = {str(f["id"]): f for f in lists or [] if f.get("id") is not None}
    actual = inflight(now) if dispatch_data is None else dispatch_data
    grouped: dict[int, dict[str, list[dict]]] = {}
    for sl in slots or []:
        lid = str(sl.get("list_id"))
        f = meta.get(lid)
        if f is None or lid in disabled or f.get("village_id") is None:
            continue
        kind = kinds.get(lid)
        if kind not in ("oasis", "farm"):
            continue
        grouped.setdefault(int(f["village_id"]), {"oasis": [], "farm": []})[kind].append(sl)

    if previous is None:
        with connect() as c:
            previous = {
                int(r["village_id"]): json.loads(r["allocation_json"])
                for r in c.execute("SELECT village_id,allocation_json FROM allocations")
            }

    out: dict[int, VillageLedger] = {}
    disabled_vids = {
        int(meta[lid]["village_id"]) for lid in disabled
        if lid in meta and meta[lid].get("village_id") is not None
    }
    for vid in sorted(set(grouped) | set(snapshot.total)):
        total = snapshot.total_for(vid)
        home = snapshot.home_for(vid)
        led = VillageLedger(vid, total, home, inflight=actual.get(vid, {}))
        out[vid] = led
        if not total or vid in disabled_vids:
            continue
        rows = grouped.get(vid, {"oasis": [], "farm": []})
        tribe = snapshot.tribe_for(vid) or ((patrol_villages or {}).get(str(vid)) or {}).get("tribe")
        art, ts = speed_inputs(state, str(vid), now)

        def need(sl: dict, troops: dict | None = None):
            item = sl if troops is None else dict(sl, troops=troops)
            return row_plan_need(item, tribe, gap, world_speed, art, ts)

        active_oasis = [s for s in rows["oasis"] if s.get("active")]
        closed_candidates = sorted(
            [s for s in rows["oasis"] if not s.get("active")
             and ((state.get("closed") or {}).get(row_key(s)) or {}).get("reason")
             not in ("sword", "ownership", "admission")],
            key=distance_of,
        )
        reserve_oasis = active_oasis + closed_candidates[: (10 if not active_oasis else 5)]
        oasis_items = [(s, p) for s in reserve_oasis if (p := need(s)) is not None]
        led.oasis_need = steady_troop_need(oasis_items, gap=gap) if oasis_items else {}

        farms = sorted([s for s in rows["farm"] if s.get("active")],
                       key=lambda s: (distance_of(s), row_key(s)))
        farm_items = [(s, p) for s in farms if (p := need(s)) is not None]
        led.non_oasis_need = steady_troop_need(farm_items, gap=gap) if farm_items else {}

        clearing = {}
        for u, n in (led.inflight.get("clear") or {}).items():
            clearing[u] = int(n)

        has_oasis = bool(rows["oasis"])
        oasis_burst: dict[str, int] = {}
        for sl in active_oasis:
            for u, n in clean(sl.get("troops")).items():
                oasis_burst[u] = oasis_burst.get(u, 0) + n

        old_caps = (previous.get(vid) or {}).get("row_caps") or {}

        for u, owned in total.items():
            if not has_oasis:
                led.oasis_budget[u] = 0
                led.non_oasis_budget[u] = owned
                continue
            reserved = int(math.ceil(int(led.oasis_need.get(u, 0)) * 1.10)) + int(clearing.get(u, 0))
            if raiding_unit(tribe, u):
                # Keep a share for oases even when the current oasis rows do not yet use this unit.
                # Units already used by oases receive the larger priority share.
                share = OASIS_MIN_SHARE if led.oasis_need.get(u, 0) else OASIS_ALTERNATE_SHARE
                reserved = max(reserved, max(1, int(math.floor(owned * share))))
            reserved = min(owned, reserved)
            non = max(0, owned - reserved)
            non_need = int(led.non_oasis_need.get(u, 0))
            led.non_oasis_budget[u] = non
            led.oasis_budget[u] = owned - min(non, non_need)

        # Determine which units currently prevent the oasis wave from leaving as a whole.
        # Allocation itself remains steady-state; pressure controls how urgently far waves shrink.
        pressured: set[str] = set()
        refused = set(((state.get("start_all_refused") or {}).get(str(vid)) or {}).get("units") or [])
        refused_at = float(((state.get("start_all_refused") or {}).get(str(vid)) or {}).get("at") or 0)
        if now - refused_at > 3600:
            refused = set()
        for u in total:
            if not has_oasis:
                continue
            burst = oasis_burst.get(u, 0)
            if (burst and home.get(u, 0) < burst) or u in refused:
                pressured.add(u)
        led.pressured = sorted(pressured)

        # Closest non-oasis rows keep their size. Farther rows share what remains.
        planned: dict[str, dict[str, int]] = {}
        plans: dict[str, dict] = {}
        for s in farms:
            troops = clean(s.get("troops"))
            p = need(s, troops) if troops else None
            planned[row_key(s)] = dict(troops)
            if p is not None:
                plans[row_key(s)] = p

        for u in sorted(set(total) | set(led.non_oasis_need)):
            cap = int(led.non_oasis_budget.get(u, 0))
            demand = int(led.non_oasis_need.get(u, 0))
            if demand <= cap:
                continue
            # Villages without oases have no competing oasis queue. Their rows are still
            # bounded by the write gateway; do not shrink every farm in those villages.
            if not has_oasis:
                continue
            # Alternate units unused by oases keep a budget, but only trim them when oases
            # actually need that unit. This preserves carrying capacity of distant farms.
            if not led.oasis_need.get(u, 0):
                continue

            used = 0.0
            overflow: list[tuple[dict, float, int]] = []
            for s in farms:
                k = row_key(s)
                n = planned[k].get(u, 0)
                p = plans.get(k)
                if not n or p is None:
                    continue
                waves = max(1.0, float(p["trip"]) / gap)
                cost = n * waves
                if not overflow and used + cost <= cap:
                    used += cost
                else:
                    overflow.append((s, waves, n))
            if not overflow:
                continue
            remaining = max(0.0, cap - used)
            overflow_cost = sum(n * waves for _, waves, n in overflow)
            ratio = remaining / overflow_cost if overflow_cost > 0 else 0.0
            for s, waves, n in overflow:
                k = row_key(s)
                current = planned[k].get(u, n)
                previous_cap = (old_caps.get(k) or {}).get(u)
                floor = _attack_floor(tribe, u)
                if previous_cap is not None:
                    # Already trimmed: keep the cap until capacity returns, avoiding repeated decay.
                    planned[k][u] = min(current, max(floor, int(previous_cap)))
                    if current < floor:
                        planned[k][u] = floor
                    continue
                if u not in pressured:
                    continue
                # Apply the steady-state reduction in bounded steps so rich targets retain
                # carrying capacity. A later shortage can trim again after the cooldown below.
                # Never trim a low-attack unit (attack < 60) below 2.
                target = max(floor, int(math.floor(current * max(ratio, MIN_TRIM_FACTOR))))
                planned[k][u] = min(current, target) if current >= floor else floor

        for s in farms:
            k = row_key(s)
            troops = clean(s.get("troops"))
            new = clean(planned.get(k) or {})
            if new != troops and new:
                led.trimmed.append((s, new))
                led.row_caps[k] = dict(new)
            elif k in old_caps:
                retained = {
                    u: max(int(n), _attack_floor(tribe, u)) for u, n in old_caps[k].items()
                    if u in troops and int(led.non_oasis_need.get(u, 0)) > int(led.non_oasis_budget.get(u, 0))
                }
                if retained:
                    led.row_caps[k] = retained
            # Invalid rows are repaired separately by the write gateway.

        # Return capacity that non-oasis rows no longer require to the oasis allocation.
        for u, owned in total.items():
            if has_oasis:
                committed_items = []
                for s in farms:
                    k = row_key(s)
                    p = need(s, planned[k]) if planned.get(k) else None
                    if p is not None:
                        committed_items.append((s, p))
                committed = int(steady_troop_need(committed_items, gap=gap).get(u, 0)) if committed_items else 0
                minimum = int(led.oasis_need.get(u, 0))
                # Unused non-oasis capacity is available to oases.
                led.oasis_budget[u] = max(
                    0, owned - min(int(led.non_oasis_budget.get(u, 0)), committed)
                )
                if minimum > led.oasis_budget[u]:
                    led.oasis_budget[u] = min(owned, minimum)
    # The last loop above is recalculated per unit; results are deterministic.
    return out


def save_allocations(ledgers: dict[int, VillageLedger]) -> None:
    now = time.time()
    with connect() as c:
        for vid, led in ledgers.items():
            if not led.total:
                continue
            c.execute(
                """INSERT INTO allocations(village_id,allocation_json,updated_at) VALUES (?,?,?)
                   ON CONFLICT(village_id) DO UPDATE SET allocation_json=excluded.allocation_json,
                   updated_at=excluded.updated_at""",
                (int(vid), json.dumps(led.summary()), now),
            )


def pending_repair_rows() -> set[str]:
    """Rows whose latest audited write was a failed repair; survives planner restarts."""
    out: set[str] = set()
    seen: set[str] = set()
    with connect() as c:
        rows = c.execute(
            """SELECT list_id,x,y,reason,status FROM troop_writes
               WHERE x IS NOT NULL AND y IS NOT NULL ORDER BY id DESC"""
        ).fetchall()
    for r in rows:
        key = f"{r['list_id']}:{r['x']}:{r['y']}"
        if key in seen:
            continue
        seen.add(key)
        if r["reason"] == "repair_unsendable_row" and r["status"] in (
            "readback_mismatch", "write_failed", "rejected", "error", "pending"
        ):
            out.add(key)
    return out


def load_snapshot(max_age: float = 30 * 60):
    """Reuse the latest persisted unified snapshot for short follow-up jobs."""
    from travian.modules.troop_snapshot import TroopSnapshot
    now = time.time()
    with connect() as c:
        rows = c.execute("SELECT * FROM village_snapshots").fetchall()
    if not rows:
        return None
    latest = max(float(r["fetched_at"]) for r in rows)
    if now - latest > max_age:
        return None
    rows = [r for r in rows if now - float(r["fetched_at"]) <= max_age]
    return TroopSnapshot(
        total={int(r["village_id"]): json.loads(r["total_json"]) for r in rows},
        home={int(r["village_id"]): json.loads(r["home_json"]) for r in rows},
        tribes={int(r["village_id"]): int(r["tribe"]) for r in rows if r["tribe"] is not None},
        fetched_at=latest,
    )


def load_ledgers() -> dict[int, VillageLedger]:
    with connect() as c:
        rows = c.execute("SELECT village_id,allocation_json FROM allocations").fetchall()
    out = {}
    for r in rows:
        a = json.loads(r["allocation_json"])
        vid = int(r["village_id"])
        out[vid] = VillageLedger(
            vid,
            total=dict(a.get("total") or {}),
            home=dict(a.get("home") or {}),
            oasis_budget=dict(a.get("oasis_budget") or {}),
            non_oasis_budget=dict(a.get("non_oasis_budget") or {}),
            oasis_need=dict(a.get("oasis_need") or {}),
            non_oasis_need=dict(a.get("non_oasis_need") or {}),
            inflight=dict(a.get("inflight") or {}),
            row_caps=dict(a.get("row_caps") or {}),
            pressured=list(a.get("pressured") or []),
        )
    return out
