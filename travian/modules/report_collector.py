"""Independent, bounded collection of battle reports and scouting reports."""
from __future__ import annotations

import json
import os
import time

from travian.browser_scheduler import checkpoint, stamp


def _cursor(store) -> dict:
    with store._connect() as c:
        c.execute("CREATE TABLE IF NOT EXISTS report_collector_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = c.execute("SELECT value FROM report_collector_state WHERE key='cursor'").fetchone()
    return json.loads(row[0]) if row else {}


def _save_cursor(store, value: dict) -> None:
    with store._connect() as c:
        c.execute(
            "INSERT INTO report_collector_state(key,value) VALUES ('cursor',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value),),
        )


def collect(page, config: dict, *, store=None, server: str | None = None, now: float | None = None,
            scout_limit: int = 12, owner_limit: int = 12, overview_limit: int = 3) -> dict:
    from travian.automations import dead_farm as df
    from travian.config import SERVER
    from travian.modules import dead_farm_map, target_admission
    from travian.modules import dead_farm_player_pause as pp
    from travian.modules import farm_owner_reports as fo
    from travian.modules.farm_disposition import _read_lists
    from travian.modules.farm_rules import is_oasis_list
    from travian.modules.manual_farm_optimizer import ingest_manual_slot_raids
    from travian.modules.runtime_config import get_param

    started = time.time()
    ts = started if now is None else float(now)
    store = store or dead_farm_map.DeadFarmStore(dead_farm_map.DEFAULT_DB_PATH)
    server = str(server or os.environ.get("TRAVIAN_SERVER") or SERVER).rstrip("/")
    result = {"raids": 0, "scouts": 0, "owners": 0, "new_lockouts": 0, "errors": []}
    print(f"[{stamp(started)}] report_collector start", flush=True)

    pending = str(get_param(config, "dead_farm.pending_list_name"))
    failed = str(get_param(config, "dead_farm.failed_list_name"))
    lists, slots = _read_lists(page)
    owners = fo.latest_snapshot_owners(store.db_path, server)
    coord = {(int(o["x"]), int(o["y"])): int(v) for v, o in owners.items()
             if o.get("x") is not None and o.get("y") is not None}
    for t in store.list_targets(server):
        coord.setdefault((int(t["x"]), int(t["y"])), int(t["village_id"]))

    rows_by_lid: dict[str, list] = {}
    for sl in slots:
        rows_by_lid.setdefault(str(sl.get("list_id")), []).append(sl)
    non_oasis = {
        int(fl["id"]) for fl in lists
        if fl.get("id") is not None and not is_oasis_list(fl, rows_by_lid.get(str(fl["id"]), []))
    }
    village_slots = [sl for sl in slots if sl.get("list_id") is not None and int(sl["list_id"]) in non_oasis]
    recorded: set[int] = set()

    def step(name, fn):
        try:
            return fn()
        except Exception as exc:
            try:
                closed = bool(page is not None and page.is_closed())
            except Exception:
                closed = False
            if closed:
                raise
            result["errors"].append(f"{name}:{type(exc).__name__}")
            print(f"[{stamp()}] report_collector {name} failed: {type(exc).__name__}: {exc}", flush=True)
            return None

    result["raids"] += step("raids", lambda: df.ingest_managed_slot_last_raids(
        store, server, lists, village_slots, coord, now=ts,
        skip_list_names={pending, failed}, recorded_tvids=recorded)) or 0
    result["raids"] += step("manual_raids", lambda: ingest_manual_slot_raids(
        page, store, server, lists, village_slots, target_vid_by_coord=coord, now=ts,
        fetch_zero_haul_overviews=False)) or 0

    def lockouts():
        target_admission.invalidate()
        policy = target_admission.load_policy(
            store.db_path, server, config=config,
            own_village_ids=[fl["village_id"] for fl in lists if fl.get("village_id") is not None],
        )
        idx = pp.load_owner_index(store, server)
        for vid, o in policy.owners.items():
            if o.get("owner_source") == "report" and o.get("x") is not None and o.get("y") is not None:
                rec = dict(o, village_id=int(vid))
                idx.by_vid[int(vid)] = rec
                idx.by_xy[(int(o["x"]), int(o["y"]))] = rec
        events = pp.collect_troop_triggers(store, server, idx, farm_lists=lists, slots=village_slots)
        new = pp.record_trigger_incidents(store, server, events, own_player_ids=set(policy.own_players), now=ts)
        target_admission.invalidate()
        return len(new)

    result["new_lockouts"] += step("lockouts", lockouts) or 0

    scouts = step("scouts", lambda: df.fetch_and_ingest_scout_reports(
        page, store, server, config=config, now=ts, limit=scout_limit)) or []
    result["scouts"] = len(scouts)
    result["new_lockouts"] += step("scout_lockouts", lockouts) or 0

    observed = step("owners", lambda: fo.observe_slot_report_owners(
        page, store.db_path, server, village_slots, non_oasis, now=ts, max_fetches=owner_limit)) or {}
    result["owners"] = int(observed.get("stored") or 0)
    target_admission.invalidate()

    if bool(get_param(config, "dead_farm.catapult_enabled")) and not bool(get_param(config, "dead_farm.dry_run")):
        def catapults():
            from travian.modules.dead_farm_catapult import fetch_and_ingest_catapult_reports
            with store._connect() as c:
                active = c.execute(
                    "SELECT 1 FROM catapult_missions WHERE server=? AND status='in_flight' LIMIT 1", (server,)
                ).fetchone()
            if active:
                own = target_admission.load_policy(
                    store.db_path, server, config=config,
                    own_village_ids=[fl["village_id"] for fl in lists if fl.get("village_id") is not None],
                ).own_players
                fetch_and_ingest_catapult_reports(page, store, server, own_player_ids=set(own), now=ts)
        step("catapults", catapults)

    # A small rotating fallback for managed targets whose farm-list row has no usable lastRaid.
    entries = []
    names = {int(fl["id"]): fl for fl in lists if fl.get("id") is not None}
    seen = set()
    for sl in village_slots:
        fl = names.get(int(sl["list_id"])) or {}
        lname = str(fl.get("name") or "").strip()
        if not df.is_managed_dead_farm_list(lname) or lname.lower() in {pending.lower(), failed.lower()}:
            continue
        if sl.get("x") is None or sl.get("y") is None or fl.get("village_id") is None:
            continue
        tvid = coord.get((int(sl["x"]), int(sl["y"])))
        if tvid and tvid not in recorded and tvid not in seen:
            seen.add(tvid)
            entries.append((int(tvid), int(fl["village_id"]), lname))
    entries.sort()
    if entries and overview_limit > 0:
        cursor = int(_cursor(store).get("overview_after") or 0)
        ordered = [e for e in entries if e[0] > cursor] + [e for e in entries if e[0] <= cursor]
        batch = ordered[:overview_limit]
        for e in batch:
            checkpoint("report_collector:overview")
            result["raids"] += step("overview", lambda e=e: df.fetch_and_ingest_probe_raids(
                page, store, server, [e], now=ts, max_targets=1)) or 0
            _save_cursor(store, {"overview_after": e[0]})
        result["new_lockouts"] += step("overview_lockouts", lockouts) or 0

    finished = time.time()
    _save = _cursor(store)
    _save["finished_at"] = finished
    _save_cursor(store, _save)
    print(
        f"[{stamp(finished)}] report_collector finish start={stamp(started)} elapsed={finished-started:.1f}s "
        f"raids={result['raids']} scouts={result['scouts']} owners={result['owners']} "
        f"new_lockouts={result['new_lockouts']} errors={result['errors']}",
        flush=True,
    )
    return result


def ensure_oasis_report_animals_schema(store) -> None:
    """Create table storing per-report oasis animal kill details (code-only; for post-ceasefire reports)."""
    with store._connect() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS oasis_report_animals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server TEXT NOT NULL,
                report_id TEXT NOT NULL,
                x INTEGER NOT NULL,
                y INTEGER NOT NULL,
                oasis_type TEXT,
                observed_at REAL NOT NULL,
                animals_json TEXT NOT NULL,
                total_animals INTEGER NOT NULL,
                UNIQUE(server, report_id)
            )
            """
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_ora_xy_time ON oasis_report_animals(server, x, y, observed_at)"
        )


def record_oasis_report_animals(
    store,
    server: str,
    *,
    report_id: str,
    x: int,
    y: int,
    animals: dict[str, int],
    oasis_type: str | None = None,
    observed_at: float | None = None,
) -> bool:
    """Persist defender animal breakdown from an oasis battle report into dead_farms.sqlite3."""
    ensure_oasis_report_animals_schema(store)
    clean = {str(k).lower(): int(v) for k, v in (animals or {}).items() if int(v or 0) > 0}
    tot = sum(clean.values())
    ts = time.time() if observed_at is None else float(observed_at)
    with store._connect() as c:
        cur = c.execute(
            """
            INSERT OR IGNORE INTO oasis_report_animals
            (server, report_id, x, y, oasis_type, observed_at, animals_json, total_animals)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(server).rstrip("/"), str(report_id), int(x), int(y), oasis_type, ts, json.dumps(clean, sort_keys=True), tot),
        )
        return cur.rowcount > 0
