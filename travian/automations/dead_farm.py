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
from travian.modules.dead_farm_sync import TieredSyncPlan, build_tiered_sync_plan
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
    _set_input(page.locator(f'input[name="troops[0][{scout_unit}]"]').first, str(max(1, int(scout_count))))
    _set_input(page.locator('input[name="x"]').first, str(int(target_x)))
    _set_input(page.locator('input[name="y"]').first, str(int(target_y)))
    # Raid/Normal attack radio (c=4 raid or c=3 normal; scouts trigger spy options on confirm page)
    _click_locator(page.locator('input[name="c"][value="4"]').first)
    _click_locator(page.locator('button#btn_ok, button[type="submit"]').first)
    page.wait_for_load_state("domcontentloaded")
    # Spy option: value="1" resources & troops, value="2" defenses & troops
    spy_val = "2" if mode == SCOUT_MODE_DEFENSE else "1"
    spy_radio = page.locator(f'input[name="spy"][value="{spy_val}"]').first
    if spy_radio.count() > 0:
        _click_locator(spy_radio)
    _click_locator(page.locator('button#btn_ok, button[type="submit"]').first)
    page.wait_for_load_state("domcontentloaded")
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

    # 1. Discover dead-farm candidates around supplied villages (or origin 0|0)
    discovered = 0
    origins = [(v.x, v.y) for v in villages] or [(0, 0)]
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
            if cand.village_id not in seen_vids:
                seen_vids.add(cand.village_id)
                db.upsert_candidate(server, cand, pending_list_name=pending_list_name, now=ts)
                discovered += 1

    # 2. Plan & optionally dispatch scouts ONLY from configured scout villages
    scout_actions = plan_next_scouts(db, server, now=ts, limit=20)
    scout_dispatches: list[dict[str, Any]] = []
    villages_list = list(villages)
    for act in scout_actions:
        # Pair against nearest raiding village if villages are provided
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
    )

    sync_plans: dict[int, TieredSyncPlan] = {}
    for vid, vplan in per_village_plans.items():
        relevant_ids = (
            {o.target_village_id for o in vplan.probe_allocations}
            | {o.target_village_id for o in vplan.tiered_allocations}
            | set(vplan.unprofitable_village_ids)
        )
        sync_plans[vid] = build_tiered_sync_plan(
            db,
            server,
            allocations=vplan.tiered_allocations,
            probe_allocations=vplan.probe_allocations,
            unprofitable_village_ids=vplan.unprofitable_village_ids,
            existing_list_names=(existing_lists_by_village or {}).get(vid, set()),
            existing_slots_by_vid=(existing_slots_by_village or {}).get(vid, {}),
            efficiency_buckets=buckets,
            pending_list_name=pending_list_name,
            probe_list_name=probe_list_name,
            failed_list_name=failed_list_name,
            target_village_ids=relevant_ids if relevant_ids else None,
        )

    return {
        "skipped": False,
        "dry_run": effective_dry_run,
        "map_synced": map_synced,
        "discovered_candidates": discovered,
        "scout_dispatches": scout_dispatches,
        "per_village_plans": per_village_plans,
        "sync_plans": sync_plans,
    }
