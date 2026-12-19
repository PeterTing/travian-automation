"""Dead-farm automation: daily map.sql sync, 2-stage scouting, probe-first efficiency tiering.

Strictly guarded behind dead_farm.enabled (default False) AND dead_farm.dry_run (default True)
so no real scouts or farm-list edits happen in-game until explicitly enabled.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from travian.config import SERVER
from travian.keyboard import button
from travian.modules.dead_farm_map import DeadFarmStore, fetch_map_sql
from travian.modules.dead_farm_planner import (
    PerVillagePlan,
    VillageSupply,
    parse_csv_tokens,
    plan_per_village_dead_farms,
    select_scout_village_for_raider,
)
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    apply_scout_report,
    parse_scout_report_html,
    plan_next_scouts,
)
from travian.modules.dead_farm_sync import TieredSyncPlan, build_tiered_sync_plan, efficiency_bucket_names
from travian.modules.runtime_config import get_param
from travian.store import update

name = "dead_farm"
DEFAULT_DB_PATH = Path("data/dead_farms.sqlite3")


def is_enabled(config: dict) -> bool:
    return bool(get_param(config, "dead_farm.enabled"))


def run(config: dict, now: float) -> dict | None:
    if not is_enabled(config):
        return None
    if now < float(config.get("clocks", {}).get("dead_farm") or 0):
        return None
    return {"function": "dead_farm", "params": {"action": "cycle"}}


def telegram_menu(config: dict):
    enabled = is_enabled(config)
    dry_run = bool(get_param(config, "dead_farm.dry_run"))
    raid_v = str(get_param(config, "dead_farm.raid_villages") or "全部")
    scout_v = str(get_param(config, "dead_farm.scout_villages") or "自動")
    return [
        [
            button(f"死羊自動：{'開' if enabled else '關'}", "au:df:" + ("0" if enabled else "1")),
            button(f"乾跑模式：{'開' if dry_run else '關'}", "au:dfdry:" + ("0" if dry_run else "1")),
        ],
        [button(f"加羊村：{raid_v}｜偵察村：{scout_v}", "au:dfn")],
    ]


def resolve_command(data: str, session: dict):
    if data == "au:dfn":
        return {"type": "menu", "menu": "automations"}
    parts = data.split(":")
    if parts[:2] == ["au", "df"] and len(parts) == 3:
        enabled = parts[2] == "1"

        def mutate(config):
            config.setdefault("params", {}).setdefault("dead_farm", {})["enabled"] = enabled
            config.setdefault("automations", {}).setdefault("dead_farm", {})["enabled"] = enabled
            if enabled:
                config.setdefault("clocks", {})["dead_farm"] = 0

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    if parts[:2] == ["au", "dfdry"] and len(parts) == 3:
        dry = parts[2] == "1"

        def mutate(config):
            config.setdefault("params", {}).setdefault("dead_farm", {})["dry_run"] = dry

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    return None


def send_scout_wave(
    page,
    *,
    source_village_id: int,
    target_x: int,
    target_y: int,
    scout_unit: str,
    scout_count: int = 1,
    mode: str = SCOUT_MODE_DEFENSE,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Dispatch a Stage-1 (defense) or Stage-2 (resources) scout wave via rally point.

    In dry_run=True mode (default), performs zero browser actions and returns the planned payload.
    """
    payload = {
        "source_village_id": int(source_village_id),
        "target_x": int(target_x),
        "target_y": int(target_y),
        "scout_unit": str(scout_unit),
        "scout_count": max(1, int(scout_count)),
        "mode": str(mode),
        "dry_run": bool(dry_run),
        "sent": False,
    }
    if dry_run or page is None:
        return payload

    from travian.modules.patrol import _click_locator, _goto, _send_url, _set_input

    _goto(page, _send_url(source_village_id))
    field = page.locator(f'input[name="{scout_unit}"], input[name$="[{scout_unit}]"]')
    if field.count() == 0:
        payload["error"] = f"scout unit input missing: {scout_unit}"
        return payload
    _set_input(field.first, str(max(1, int(scout_count))))
    form = field.first.locator("xpath=ancestor::form[1]")
    x_box = form.locator('input[name="x"], input[name="xCoord"]')
    y_box = form.locator('input[name="y"], input[name="yCoord"]')
    if x_box.count() == 0 or y_box.count() == 0:
        payload["error"] = "coordinate inputs missing"
        return payload
    _set_input(x_box.first, str(int(target_x)))
    _set_input(y_box.first, str(int(target_y)))
    raid_radio = form.locator('input[name="eventType"][value="4"], input[name="c"][value="4"]')
    if raid_radio.count() > 0:
        raid_radio.first.check()
    submit = form.locator("button#btn_ok, button.green, button[type=submit]")
    if submit.count() == 0 or not _click_locator(submit.first):
        payload["error"] = "send submit failed"
        return payload
    page.wait_for_timeout(800)
    # Spy option on confirm page: value="1" resources & troops, value="2" defenses & troops
    spy_val = "2" if mode == SCOUT_MODE_DEFENSE else "1"
    spy_radio = page.locator(f'input[name="spy"][value="{spy_val}"]')
    if spy_radio.count() > 0:
        spy_radio.first.check()
    confirm = page.locator("button#confirmSendTroops, button.rallyPointConfirm, button#btn_ok")
    if confirm.count() == 0:
        payload["error"] = "confirm button missing"
        return payload
    if not _click_locator(confirm.first):
        payload["error"] = "confirm click failed"
        return payload
    page.wait_for_timeout(600)
    error = page.locator(".error, .errorMessage")
    if error.count() > 0:
        try:
            if error.first.is_visible():
                msg = (error.first.inner_text() or "").strip()
                if msg:
                    payload["error"] = msg[:120]
                    return payload
        except Exception:
            pass
    payload["sent"] = True
    return payload


def ingest_scout_reports_html(
    store: DeadFarmStore,
    server: str,
    reports_by_vid: list[tuple[int, str]],
    *,
    config: dict,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Parse scout report HTML pages and advance targets through the 2-stage state machine."""
    cooldown = float(get_param(config, "dead_farm.rescout_cooldown_hours"))
    pending_name = str(get_param(config, "dead_farm.pending_list_name"))
    failed_name = str(get_param(config, "dead_farm.failed_list_name"))
    results = []
    for vid, html in reports_by_vid:
        parsed = parse_scout_report_html(html)
        trans = apply_scout_report(
            store,
            server,
            vid,
            parsed,
            now=now,
            rescout_cooldown_hours=cooldown,
            pending_list_name=pending_name,
            failed_list_name=failed_name,
        )
        results.append({
            "village_id": trans.village_id,
            "previous_state": trans.previous_state,
            "new_state": trans.new_state,
            "reason": trans.reason,
        })
    return results



def collect_farm_list_dedupe_state(
    farm_lists: list[dict],
    slots: list[dict],
    *,
    managed_list_names: set[str] | None = None,
) -> dict[str, Any]:
    """Collect global cross-village, cross-list deduplication coordinates from ALL farm lists.

    Any (x, y) present in ANY farm list of ANY village on the account (oasis, dead, dead-h,
    fat, next target, manual, auto-dead-*, active OR inactive) is captured in
    all_existing_coords. Coordinates in any non-managed list are captured in
    external_existing_coords and must NEVER be scouted or added to any dead-farm list.
    """
    managed = {str(n).strip().lower() for n in (managed_list_names or set()) if str(n).strip()}
    list_meta: dict[Any, dict] = {}
    existing_lists_by_village: dict[int, set[str]] = {}

    for fl in farm_lists or []:
        lid = fl.get("id")
        lname = str(fl.get("name") or "").strip()
        vid_raw = fl.get("village_id")
        vid = int(vid_raw) if vid_raw is not None else None
        if lid is not None:
            list_meta[lid] = {"name": lname, "village_id": vid}
            list_meta[str(lid)] = {"name": lname, "village_id": vid}
        if vid is not None and lname:
            existing_lists_by_village.setdefault(vid, set()).add(lname)

    all_existing_coords: set[tuple[int, int]] = set()
    external_existing_coords: set[tuple[int, int]] = set()
    managed_coords_by_village: dict[int, set[tuple[int, int]]] = {}

    for slot in slots or []:
        sx = slot.get("x")
        sy = slot.get("y")
        if sx is None or sy is None:
            continue
        coord = (int(sx), int(sy))
        all_existing_coords.add(coord)

        lid = slot.get("list_id")
        meta = list_meta.get(lid) or list_meta.get(str(lid)) or {}
        lname = str(slot.get("list_name") or meta.get("name") or "").strip()
        vid_raw = slot.get("village_id") if slot.get("village_id") is not None else meta.get("village_id")
        vid = int(vid_raw) if vid_raw is not None else None

        if lname and lname.lower() in managed:
            if vid is not None:
                managed_coords_by_village.setdefault(vid, set()).add(coord)
        else:
            external_existing_coords.add(coord)

    return {
        "all_existing_coords": all_existing_coords,
        "external_existing_coords": external_existing_coords,
        "existing_lists_by_village": existing_lists_by_village,
        "managed_coords_by_village": managed_coords_by_village,
    }


def load_live_dead_farm_context(
    page,
    config: dict,
    store: DeadFarmStore,
    server: str,
    *,
    managed_list_names: set[str] | None = None,
) -> dict[str, Any]:
    """Read live account farm lists, slots (active & inactive), villages, and home troops."""
    from travian.modules.dead_farm_planner import parse_raid_village_specs, village_matches_selector
    from travian.modules.farm_list import fill_missing_rows, list_farm_lists, open_farm_lists
    from travian.modules.patrol import _home_troops, learn_village, read_player, red_sword_slots

    open_farm_lists(page, fresh=True)
    farm_lists = list_farm_lists(page)
    slots = red_sword_slots(page)
    slots = fill_missing_rows(page, farm_lists, slots)
    dedupe = collect_farm_list_dedupe_state(farm_lists, slots, managed_list_names=managed_list_names)

    player = read_player(page) or {}
    saved_villages = (
        config.get("automations", {})
        .get("farm_list", {})
        .get("patrol", {})
        .get("villages", {})
    ) or {}
    merged_meta: dict[int, dict[str, Any]] = {}
    for raw_vid, info in saved_villages.items():
        try:
            vid = int(raw_vid)
        except (TypeError, ValueError):
            continue
        if isinstance(info, dict):
            merged_meta[vid] = {"name": str(info.get("name") or ""), "tribe": info.get("tribe")}
    for raw_vid, info in (player.get("villages") or {}).items():
        try:
            vid = int(raw_vid)
        except (TypeError, ValueError):
            continue
        cur = merged_meta.setdefault(vid, {"name": "", "tribe": None})
        if info.get("name"):
            cur["name"] = str(info["name"])
        if info.get("tribe") is not None:
            cur["tribe"] = info["tribe"]

    map_rows = store.latest_villages_by_ids(server, list(merged_meta.keys()))
    own_player_ids = {
        int(r["player_id"])
        for r in map_rows.values()
        if r.get("player_id") is not None
    }

    # Build initial VillageSupply stubs so we can resolve which villages actually need troop reads
    stub_villages: list[VillageSupply] = []
    for vid, meta in sorted(merged_meta.items()):
        mrow = map_rows.get(vid)
        if not mrow:
            continue
        tribe = meta.get("tribe") or mrow.get("tribe_id") or player.get("account") or 1
        stub_villages.append(
            VillageSupply(
                village_id=vid,
                name=meta.get("name") or str(mrow.get("village_name") or vid),
                x=int(mrow["x"]),
                y=int(mrow["y"]),
                tribe=int(tribe),
                available_troops={},
            )
        )

    raid_cfg = str(get_param(config, "dead_farm.raid_villages") or "")
    scout_cfg = str(get_param(config, "dead_farm.scout_villages") or "")
    needed_tokens: list[str] = []
    for r_tok, s_tok in parse_raid_village_specs(raid_cfg):
        needed_tokens.append(r_tok)
        if s_tok:
            needed_tokens.append(s_tok)
    needed_tokens.extend(parse_csv_tokens(scout_cfg))

    villages_out: list[VillageSupply] = []
    for stub in stub_villages:
        troops: dict[str, int] = {}
        tribe = stub.tribe
        if not needed_tokens or village_matches_selector(stub, needed_tokens):
            try:
                form_info = learn_village(page, stub.village_id) or {}
                raw_home = _home_troops(page) or {}
                troops = {str(k): int(v) for k, v in raw_home.items() if int(v or 0) > 0}
                if form_info.get("tribe") is not None:
                    tribe = int(form_info["tribe"])
            except Exception as exc:
                print(f"dead_farm: failed reading troops for {stub.name} ({stub.village_id}): {exc}", flush=True)
        villages_out.append(
            VillageSupply(
                village_id=stub.village_id,
                name=stub.name,
                x=stub.x,
                y=stub.y,
                tribe=tribe,
                available_troops=troops,
            )
        )

    return {
        "villages": villages_out,
        "own_player_ids": own_player_ids,
        "own_village_ids": set(merged_meta.keys()),
        **dedupe,
    }


def run_dead_farm_cycle(
    page,
    config: dict,
    *,
    villages: list[VillageSupply] = (),
    store: DeadFarmStore | None = None,
    server: str = SERVER,
    now: float | None = None,
    dry_run: bool | None = None,
    sync_map_sql: bool = True,
    existing_lists_by_village: dict[int, set[str]] | None = None,
    existing_slots_by_village: dict[int, dict[int, dict]] | None = None,
    global_existing_coords: set[tuple[int, int]] | None = None,
    managed_coords_by_village: dict[int, set[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    """Execute one guarded dead-farm discovery, scouting, probing, and tier-sync cycle."""
    ts = time.time() if now is None else float(now)
    effective_dry_run = bool(get_param(config, "dead_farm.dry_run")) if dry_run is None else bool(dry_run)

    if not is_enabled(config):
        return {
            "skipped": True,
            "reason": "dead_farm.enabled is False",
            "dry_run": effective_dry_run,
        }

    db = store or DeadFarmStore(DEFAULT_DB_PATH)
    today = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
    map_synced = False
    if sync_map_sql and today not in db.snapshot_dates(server):
        sql_text, _sha = fetch_map_sql(server)
        db.ingest_map_sql(server, today, sql_text)
        map_synced = True

    map_radius = int(get_param(config, "dead_farm.map_radius"))
    inactive_days = int(get_param(config, "dead_farm.inactive_days"))
    max_distance = float(get_param(config, "dead_farm.max_distance"))
    min_pop = int(get_param(config, "dead_farm.min_population"))
    max_pop = int(get_param(config, "dead_farm.max_population"))
    excl_alliances = parse_csv_tokens(get_param(config, "dead_farm.excluded_alliances"))
    excl_players = parse_csv_tokens(get_param(config, "dead_farm.excluded_players"))
    raid_villages_cfg = str(get_param(config, "dead_farm.raid_villages") or "")
    scout_villages_cfg = str(get_param(config, "dead_farm.scout_villages") or "")
    probe_list_name = str(get_param(config, "dead_farm.probe_list_name"))
    probe_min_raids = int(get_param(config, "dead_farm.probe_min_raids"))
    pending_list_name = str(get_param(config, "dead_farm.pending_list_name"))
    failed_list_name = str(get_param(config, "dead_farm.failed_list_name"))
    min_eff = float(get_param(config, "dead_farm.min_efficiency_ratio"))
    buckets = str(get_param(config, "dead_farm.efficiency_buckets"))
    haul_window = float(get_param(config, "dead_farm.haul_window_hours"))

    managed_names = {
        pending_list_name,
        probe_list_name,
        failed_list_name,
        *efficiency_bucket_names(buckets),
    }

    villages_list = list(villages)
    own_player_ids: set[int] = set()
    own_village_ids: set[int] = {v.village_id for v in villages_list}
    external_coords: set[tuple[int, int]] = set(global_existing_coords or set())
    all_existing_coords: set[tuple[int, int]] = set(global_existing_coords or set())
    managed_by_vid: dict[int, set[tuple[int, int]]] = dict(managed_coords_by_village or {})
    lists_by_vid: dict[int, set[str]] = dict(existing_lists_by_village or {})

    if page is not None and not villages_list and global_existing_coords is None:
        live = load_live_dead_farm_context(
            page, config, db, server, managed_list_names=managed_names
        )
        villages_list = live["villages"]
        own_player_ids = set(live["own_player_ids"])
        own_village_ids = set(live["own_village_ids"])
        external_coords = set(live["external_existing_coords"])
        all_existing_coords = set(live["all_existing_coords"])
        managed_by_vid = dict(live["managed_coords_by_village"])
        lists_by_vid = dict(live["existing_lists_by_village"])

    # 1. Discover dead-farm candidates around supplied villages (or origin 0|0)
    discovered = 0
    excluded_by_dedupe = 0
    origins = [(v.x, v.y) for v in villages_list] or [(0, 0)]
    seen_vids: set[int] = set()
    for ox, oy in origins:
        cands = db.detect_dead_farms(
            server,
            origin=(ox, oy),
            inactive_days=inactive_days,
            max_distance=max_distance,
            min_population=min_pop,
            max_population=max_pop,
            excluded_alliance_names=excl_alliances,
            excluded_player_names=excl_players,
            map_radius=map_radius,
        )
        for cand in cands:
            if cand.village_id in seen_vids:
                continue
            seen_vids.add(cand.village_id)
            if cand.village_id in own_village_ids or (
                cand.player_id is not None and int(cand.player_id) in own_player_ids
            ):
                continue
            if (int(cand.x), int(cand.y)) in all_existing_coords:
                excluded_by_dedupe += 1
                continue
            db.upsert_candidate(server, cand, pending_list_name=pending_list_name, now=ts)
            discovered += 1

    # 2. Plan & optionally dispatch scouts ONLY from configured scout villages
    scout_actions = plan_next_scouts(
        db,
        server,
        now=ts,
        limit=20,
        excluded_coords=all_existing_coords,
    )
    scout_dispatches: list[dict[str, Any]] = []
    for act in scout_actions:
        if villages_list:
            nearest_raider = min(
                villages_list,
                key=lambda v: ((v.x - act.x) ** 2 + (v.y - act.y) ** 2, v.village_id),
            )
            chosen = select_scout_village_for_raider(
                nearest_raider,
                act.x,
                act.y,
                villages_list,
                raid_villages=raid_villages_cfg,
                scout_villages=scout_villages_cfg,
                map_radius=map_radius,
            )
        else:
            chosen = None
        if chosen is None:
            scout_dispatches.append({
                "target_village_id": act.village_id,
                "mode": act.mode,
                "skipped": True,
                "reason": "no_configured_scout_village_available",
            })
            continue
        sv, scout_unit = chosen
        try:
            scout_dispatches.append(
                send_scout_wave(
                    page,
                    source_village_id=sv.village_id,
                    target_x=act.x,
                    target_y=act.y,
                    scout_unit=scout_unit,
                    mode=act.mode,
                    dry_run=effective_dry_run,
                )
            )
        except Exception as exc:
            scout_dispatches.append({
                "target_village_id": act.village_id,
                "source_village_id": sv.village_id,
                "target_x": act.x,
                "target_y": act.y,
                "mode": act.mode,
                "sent": False,
                "error": str(exc),
            })

    # 3. Per-village probe-first & efficiency-tiered allocation + diff plans
    all_targets = db.list_targets(server)
    metrics_by_vid = {
        int(t["village_id"]): db.get_raid_metrics(server, int(t["village_id"]), window_hours=haul_window, now=ts)
        for t in all_targets
    }
    per_village_plans: dict[int, PerVillagePlan] = plan_per_village_dead_farms(
        all_targets,
        villages_list,
        raid_villages=raid_villages_cfg,
        scout_villages=scout_villages_cfg,
        raid_metrics_by_vid=metrics_by_vid,
        probe_min_raids=probe_min_raids,
        min_efficiency_ratio=min_eff,
        world_speed=float(get_param(config, "dead_farm.world_speed")),
        troop_speed_multiplier=float(get_param(config, "dead_farm.troop_speed_multiplier")),
        wave_interval_minutes=float(get_param(config, "dead_farm.wave_interval_minutes")),
        max_expected_loss=float(get_param(config, "dead_farm.max_zero_loss_rate")),
        map_radius=map_radius,
        excluded_coords=external_coords,
    )

    sync_plans: dict[int, TieredSyncPlan] = {}
    for vid, vplan in per_village_plans.items():
        relevant_ids = (
            {o.target_village_id for o in vplan.probe_allocations}
            | {o.target_village_id for o in vplan.tiered_allocations}
            | set(vplan.unprofitable_village_ids)
        )
        other_managed: set[tuple[int, int]] = set()
        for ovid, ocoords in managed_by_vid.items():
            if ovid != vid:
                other_managed.update(ocoords)
        sync_plans[vid] = build_tiered_sync_plan(
            db,
            server,
            allocations=vplan.tiered_allocations,
            probe_allocations=vplan.probe_allocations,
            unprofitable_village_ids=vplan.unprofitable_village_ids,
            existing_list_names=lists_by_vid.get(vid, set()),
            existing_slots_by_vid=(existing_slots_by_village or {}).get(vid, {}),
            efficiency_buckets=buckets,
            pending_list_name=pending_list_name,
            probe_list_name=probe_list_name,
            failed_list_name=failed_list_name,
            target_village_ids=relevant_ids if relevant_ids else None,
            excluded_coords=external_coords | other_managed,
        )

    scouts_sent = sum(1 for s in scout_dispatches if s.get("sent"))
    print(
        f"dead_farm: dry_run={effective_dry_run} map_synced={map_synced} "
        f"discovered={discovered} excluded_dedupe={excluded_by_dedupe} "
        f"existing_coords={len(all_existing_coords)} "
        f"scouts_sent={scouts_sent}/{len(scout_dispatches)} "
        f"raiders={len(per_village_plans)}",
        flush=True,
    )

    return {
        "skipped": False,
        "dry_run": effective_dry_run,
        "map_synced": map_synced,
        "discovered_candidates": discovered,
        "excluded_by_dedupe": excluded_by_dedupe,
        "existing_coords_count": len(all_existing_coords),
        "scout_dispatches": scout_dispatches,
        "per_village_plans": per_village_plans,
        "sync_plans": sync_plans,
    }
