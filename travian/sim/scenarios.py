"""End-to-end simulation scenarios: Ceasefire Recovery + 12+ cycles + design comparisons."""
from __future__ import annotations

import json
import tempfile
import weakref
from pathlib import Path
from typing import Any

from travian.sim.competitors import analyze_oasis_cache, infer_competitors_from_map
from travian.sim.discovery_pipeline import simulate_observation
from travian.sim.game_port_adapter import SimGamePage
from travian.sim.validation import OBSERVED_VILLAGE_SPEED
from travian.sim.world import (
    SimDeadFarm,
    SimFarmList,
    SimOasis,
    SimSlot,
    SimVillage,
    TravianSimWorld,
)
from travian.v2.ceasefire import run_ceasefire_recovery
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, RaidStat, TargetRecord
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    canonical_oasis_troops,
    classify_slot_is_oasis,
    clean_troops,
    is_canonical_oasis,
    is_holding_list_name,
    troop_replacement_cost,
)
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway



SIM_MAP_SERVER = "https://rog.x1.asia.travian.com"


def _seed_sim_map(db_path: Path, world: Any, *, day_index: int) -> None:
    """Write the simulated map into a real DeadFarmStore schema.

    Three identical earlier daily snapshots establish inactivity; each simulated day
    appends the current owners so conquests show up in the production map diff.
    """
    import sqlite3
    from datetime import date, timedelta

    from travian.modules.dead_farm_map import DeadFarmStore

    DeadFarmStore(db_path)
    base = date(2026, 12, 28)
    dates = [base + timedelta(days=i) for i in range(3)] if day_index <= 0 else [base + timedelta(days=3 + day_index)]
    if day_index <= 0:
        dates = [base - timedelta(days=2), base - timedelta(days=1), base]
    conn = sqlite3.connect(db_path)
    try:
        for d in dates:
            ds = d.isoformat()
            rows = []
            for df in world.dead_farms.values():
                rows.append((
                    SIM_MAP_SERVER, ds, int(df.village_id), 0, int(df.x), int(df.y), int(df.tribe),
                    str(df.name), int(df.player_id), str(df.player_name), int(df.alliance_id or 0) or None,
                    str(df.alliance_name or ""), int(df.population), 0,
                ))
            conn.execute(
                "INSERT OR IGNORE INTO map_snapshots(server, snapshot_date, sha256, village_count, fetched_at) VALUES (?,?,?,?,?)",
                (SIM_MAP_SERVER, ds, f"sim-{ds}-{len(rows)}-{sum(r[8] for r in rows)}", len(rows), world.now),
            )
            conn.executemany(
                """INSERT OR REPLACE INTO village_snapshots(server, snapshot_date, village_id, field_id, x, y,
                   tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
        conn.commit()
    finally:
        conn.close()


def _sim_reports(world: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    scouts: list[dict[str, Any]] = []
    raids: list[dict[str, Any]] = []
    demol: list[dict[str, Any]] = []
    for i, rep in enumerate(world.reports):
        kind = str(rep.get("kind") or "")
        xy = str(rep.get("xy") or "")
        if kind in ("scout_res", "scout_def"):
            resources = rep.get("resources") or {}
            scouts.append({
                "id": f"sim-scout-{i}",
                "xy": xy,
                "mode": "resources" if kind == "scout_res" else "defense",
                "scout_died": not bool(rep.get("ok", True)),
                "has_defenders": bool(rep.get("has_defenders")),
                "defenders": dict(rep.get("defenders") or {}),
                "wall": int(rep.get("wall_level") or 0),
                "residence": int(rep.get("residence_level") or 0),
                "palace": 0,
                "max_res": int(sum(float(v or 0) for v in resources.values())) if isinstance(resources, dict) else None,
                "at": float(rep.get("at") or 0.0),
            })
        elif kind == "raid" and not rep.get("is_oasis"):
            raids.append({
                "id": f"sim-raid-{i}",
                "xy": xy,
                "haul": float(rep.get("haul") or 0.0),
                "carry": float(rep.get("carry") or 0.0),
                "troops": 2,
                "losses": dict(rep.get("losses") or {}),
                "source_vid": int(rep.get("source_vid") or 0),
                "sword": str(rep.get("sword") or "green"),
                "at": float(rep.get("at") or 0.0),
            })
        elif kind == "demolish":
            for b, key in (("wall", "wall_after"), ("residence", "residence_after")):
                demol.append({
                    "id": f"sim-demolish-{i}-{b}",
                    "xy": xy,
                    "building": b,
                    "result_level": int(rep.get(key) or 0) if rep.get("ok", True) else None,
                    "at": float(rep.get("at") or 0.0),
                })
    return scouts, raids, demol

def build_world_from_real_snapshot(
    baseline_json: str | Path,
    vm_samples_json: str | Path,
    oasis_cache_db: str | Path,
    *,
    v1_intel_json: str | Path | None = None,
    with_competitors: bool = True,
    seed: int = 20261231,
    respawn_profile: str = "slow",
) -> tuple[TravianSimWorld, dict[str, TargetRecord], dict[str, OasisMeta], dict[str, RaidStat]]:
    """Build a high-fidelity TravianSimWorld from the real 2026-12-31 baseline & map.sql."""
    base = json.loads(Path(baseline_json).read_text(encoding="utf-8"))
    samples = json.loads(Path(vm_samples_json).read_text(encoding="utf-8"))
    vmap = {int(v["village_id"]): v for v in samples.get("villages_map", [])}
    vmap_by_xy = {f"{int(v['x'])}|{int(v['y'])}": v for v in samples.get("villages_map", [])}

    world = TravianSimWorld(seed=seed, respawn_profile=respawn_profile)
    # 1. Load our villages (post-ceasefire: all troops returned home -> home_troops == total_troops)
    for vid_str, vraw in (base.get("villages") or {}).items():
        vid = int(vid_str)
        m = vmap.get(vid, {})
        ts_lvl, art = OBSERVED_VILLAGE_SPEED.get(vid, (0, 1.0))
        tot = {u: int(n) for u, n in (vraw.get("total_troops") or {}).items() if int(n or 0) > 0}
        world.add_village(SimVillage(
            village_id=vid,
            name=str(m.get("village_name") or vraw.get("name") or vid),
            tribe=int(vraw.get("tribe") or m.get("tribe_id") or 1),
            x=int(m.get("x") or 0),
            y=int(m.get("y") or 0),
            home_troops=dict(tot),  # Ceasefire: troops back home
            total_troops=dict(tot),
            tournament_level=ts_lvl,
            artifact_factor=art,
            disabled=(vid in DISABLED_VILLAGES),
        ))

    # 2. Load real farm lists & slots, plus populate oases and dead farms
    targets: dict[str, TargetRecord] = {}
    oasis_meta: dict[str, OasisMeta] = {}
    raid_stats: dict[str, RaidStat] = {}
    if v1_intel_json and Path(v1_intel_json).exists():
        intel = json.loads(Path(v1_intel_json).read_text(encoding="utf-8"))
        for k, v in (intel.get("targets") or {}).items():
            targets[k] = TargetRecord(**v)
        for k, v in (intel.get("oasis_meta") or {}).items():
            oasis_meta[k] = OasisMeta(**v)
        for k, v in (intel.get("raid_stats") or {}).items():
            raid_stats[k] = RaidStat(**v)
    next_df_id = 80000
    for lst in base.get("lists") or []:
        lid = int(lst["list_id"])
        vid = int(lst["village_id"])
        lname = str(lst["name"])
        fl = SimFarmList(
            list_id=lid,
            village_id=vid,
            name=lname,
            only_losses=bool(lst.get("only_losses", True)),
        )
        for s in lst.get("slots") or []:
            sid = int(s["slot_id"])
            x, y = int(s["x"]), int(s["y"])
            xy = f"{x}|{y}"
            troops = {u: int(n) for u, n in (s.get("troops") or {}).items() if int(n or 0) > 0}
            tt = str(s.get("target_type") or "").lower()
            is_o = (tt == "3" or "oasis" in tt or "oasis" in lname.lower() or "brick" in lname.lower() or "iron" in lname.lower() or "wood" in lname.lower())
            fl.slots[sid] = SimSlot(
                slot_id=sid, list_id=lid, village_id=vid, list_name=lname,
                x=x, y=y, troops=troops, active=bool(s.get("active")),
                is_oasis=is_o, target_name=str(s.get("target_name") or ""),
            )
            if is_o:
                if xy not in world.oases:
                    otype = "clay" if ("brick" in lname.lower() or "iron" in lname.lower()) else "crop"
                    world.add_oasis(SimOasis(x=x, y=y, oasis_type=otype))
                    oasis_meta.setdefault(xy, OasisMeta(xy=xy, oasis_type=otype))
            else:
                if xy not in world.dead_farms:
                    mv = vmap_by_xy.get(xy)
                    pid = int(mv["player_id"]) if mv else next_df_id
                    pname = str(mv["player_name"]) if mv else f"Dead-{xy}"
                    aid = int(mv["alliance_id"] or 0) if mv else 0
                    aname = str(mv["alliance_name"] or "") if mv else ""
                    pop = int(mv["population"] or 250) if mv else 250
                    rs = raid_stats.get(xy)
                    if rs is not None and rs.avg_haul > 0:
                        # Calibrate per-resource hourly prod from real historical avg_haul per 11-min cycle
                        total_res_hr = max(120.0, min(8000.0, rs.avg_haul * (60.0 / 11.0)))
                        prod = total_res_hr / 4.0
                    else:
                        prod = max(60.0, min(650.0, pop * 1.1))
                    world.add_dead_farm(SimDeadFarm(
                        village_id=int(mv["village_id"]) if mv else next_df_id,
                        x=x, y=y, name=str(s.get("target_name") or pname),
                        tribe=int(mv["tribe_id"]) if mv else 1,
                        player_id=pid,
                        alliance_id=aid, alliance_name=aname,
                        population=pop, is_natars=(pid == 1),
                        production_per_hour={"wood": prod, "clay": prod, "iron": prod, "crop": prod},
                        resources={"wood": prod * 3, "clay": prod * 3, "iron": prod * 3, "crop": prod * 3},
                    ))
                    df_ref = world.dead_farms[xy]
                    df_loot = int(sum(df_ref.resources.values()))
                    targets.setdefault(xy, TargetRecord(
                        xy=xy, x=x, y=y, village_id=int(mv["village_id"]) if mv else next_df_id,
                        player_id=pid,
                        alliance_id=aid, alliance_name=aname,
                        pop=pop,
                        lootable=df_loot,
                        is_natars=(pid == 1),
                    ))
                    if targets[xy].pop <= 0:
                        targets[xy].pop = pop
                    if targets[xy].lootable <= 0:
                        targets[xy].lootable = df_loot
                    next_df_id += 1
        world.farm_lists[lid] = fl

    # 3. Competitors from real map.sql + oasis_cache.sqlite3
    if with_competitors:
        oc = analyze_oasis_cache(oasis_cache_db)
        our_oasis_v = [
            (v.village_id, v.x, v.y)
            for v in world.villages.values()
            if v.village_id in (17314, 18818, 18059, 18256)
        ]
        world.competitors = infer_competitors_from_map(
            samples.get("villages_map", []),
            our_oasis_v,
            oasis_empty_ratio=float(oc.get("empty_ratio", 0.5)),
        )

    return world, targets, oasis_meta, raid_stats


def run_ceasefire_and_cycles_simulation(
    baseline_json: str | Path,
    vm_samples_json: str | Path,
    oasis_cache_db: str | Path,
    *,
    v1_intel_json: str | Path | None = None,
    mode: str = "same_unit",
    cycles: int = 12,
    cycle_seconds: float = 660.0,
    with_competitors: bool = True,
    ledger_path: str | Path | None = None,
    cutover_batch_rows: int = 25,
    seed: int = 20261231,
    respawn_profile: str = "slow",
    discovery_pipeline: bool = True,
) -> dict[str, Any]:
    """Run full Ceasefire Recovery + N cycles (11 min each) and verify every invariant per cycle."""
    world, targets, oasis_meta, raid_stats = build_world_from_real_snapshot(
        baseline_json, vm_samples_json, oasis_cache_db,
        v1_intel_json=v1_intel_json,
        with_competitors=with_competitors, seed=seed, respawn_profile=respawn_profile,
    )
    orig_2237_xys = {
        f"{sl.x}|{sl.y}"
        for fl in world.farm_lists.values()
        if fl.list_id == 2237
        for sl in fl.slots.values()
    }
    # Simulate 4 hours of ceasefire animal respawn
    respawned_during_ceasefire = world.simulate_ceasefire_respawn(hours=4.0)
    # Sync fresh sampler snapshot into oasis_meta before ceasefire recovery
    for oxy, oobj in world.oases.items():
        om_s = oasis_meta.get(oxy)
        if om_s is not None:
            om_s.animals = dict(oobj.animals)
            om_s.observed_age_hours = 0.0

    page = SimGamePage(world)
    gw = WriteGateway(page=page)
    preflight = gw.enable_preflight(oasis_meta=oasis_meta)
    org = ListOrganizer(mode=mode)  # type: ignore[arg-type]
    history_tmp = tempfile.TemporaryDirectory(prefix="travian-sim-clearing-")
    orch = V2Orchestrator(
        organizer=org,
        gateway=gw,
        cycle_budget_s=420.0,
        max_clearing_per_cycle=20,
        shadow_mode=False,
        clearing_history_path=str(Path(history_tmp.name) / "v2_clearing_history.sqlite3"),
        wall_clock=lambda: world.now,
    )
    weakref.finalize(orch, history_tmp.cleanup)
    sender = Sender(gateway=gw, interval_seconds=cycle_seconds)

    # Step 0: Ceasefire recovery BEFORE first Start all
    villages = page.fetch_live_villages()
    slots = page.fetch_live_farm_lists(refresh=True)
    cf_res = run_ceasefire_recovery(
        gateway=gw,
        orchestrator=orch,
        villages=villages,
        slots=slots,
        targets=targets,
        oasis_meta=oasis_meta,
        max_clearing_waves=60,
        now=world.now,
    )

    per_cycle_checks: list[dict[str, Any]] = []
    discovery_runs: list[dict[str, Any]] = []
    sim_start = world.now
    discovery = None
    discovery_db = None
    discovery_tmp = None
    if discovery_pipeline:
        from travian.v2.discovery_pipeline import DiscoveryParams, DiscoveryPipeline

        discovery_tmp = tempfile.TemporaryDirectory(prefix="travian-sim-discovery-")
        discovery_db = Path(discovery_tmp.name) / "dead_farms.sqlite3"
        discovery = DiscoveryPipeline(
            gateway=gw,
            observation=orch.observation,
            data_dir=discovery_tmp.name,
            db_path=discovery_db,
            params=DiscoveryParams(),
        )
        orch.observation.store_path = Path(discovery_tmp.name) / "v2_observation.json"
    _cycle_now = [0]
    processed_reports = 0
    cutover_done = False

    for c_idx in range(1, cycles + 1):
        _cycle_now[0] = c_idx
        # Inject realistic mid-simulation events
        if c_idx == 4:
            # Conquest event on a dead farm
            any_df = next((xy for xy, df in world.dead_farms.items() if not df.is_natars), None)
            if any_df:
                world.inject_event_conquest(any_df, new_player_id=113, new_player_name="Solomon", alliance_name="KOALA")
                ax, ay = map(int, any_df.split("|")); targets[any_df] = TargetRecord(xy=any_df, x=ax, y=ay, player_id=113, alliance_name="KOALA")
        if c_idx == 6:
            # Sudden defenders appear in a dead farm -> triggers red/yellow sword
            any_df = next((xy for xy, df in world.dead_farms.items() if not df.is_natars and not df.defenders), None)
            if any_df:
                world.inject_event_sudden_defenders(any_df, {"t1": 200, "t2": 200})

        # 0. Dead-farm discovery pipeline: the SAME production path as live_runner.
        villages = page.fetch_live_villages()
        slots = page.fetch_live_farm_lists(refresh=True)
        if discovery is not None:
            _seed_sim_map(discovery_db, world, day_index=int((world.now - sim_start) // 86400))
            srep, rrep, drep = _sim_reports(world)
            discovery.observation = orch.observation
            dsum = discovery.run(
                villages=villages, slots=slots, targets=targets, oasis_meta=oasis_meta,
                now=world.now, scout_reports=srep, raid_reports=rrep, demolish_reports=drep,
            )
            discovery_runs.append(dsum.as_dict())
            orch.organizer.observation_pins = discovery.observation_pins()
            discovery.bind_koala_organizer(orch.organizer)
            slots = page.fetch_live_farm_lists(refresh=True)

        # 1. Run V2Orchestrator cycle (reorganize, clearing queue, quarantine)
        orch_rep = orch.run_cycle(
            villages=villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            raid_stats=raid_stats,
        )

        # 2. Interleaved resumable oasis cutover batch (never blocks run_cycle!)
        cutover_status = None
        if ledger_path is not None and not cutover_done:
            fresh = page.fetch_live_farm_lists(refresh=True)
            cr = orch.run_oasis_cutover(
                villages=villages,
                slots=fresh,
                targets=targets,
                oasis_meta=oasis_meta,
                ledger_path=str(ledger_path),
                resume=True,
                max_rows=cutover_batch_rows,
            )
            cutover_status = cr.get("status")
            if cutover_status in ("completed", "already_completed"):
                cutover_done = True

        # 3. Sender presses Start all
        sent_before = world.total_raids_sent
        ref_before = world.total_raids_refused
        ev = sender.press_once()
        sent_cnt = world.total_raids_sent - sent_before
        refused_cnt = world.total_raids_refused - ref_before

        # Check all invariants right after Start all
        live_slots = page.fetch_live_farm_lists(refresh=True)
        by_lid: dict[int, list] = {}
        low_atk_single = 0
        holding_active = 0
        non_canonical_oasis = 0
        active_non_canonical_oasis = 0
        for sl in live_slots:
            if sl.village_id in DISABLED_VILLAGES:
                continue
            by_lid.setdefault(sl.list_id, []).append(sl)
            v = villages.get(sl.village_id)
            if sl.active and is_holding_list_name(sl.list_name):
                holding_active += 1
            if sl.active and v is not None:
                for u, n in sl.troops.items():
                    if n == 1 and attack_floor(v.tribe, u) >= 2:
                        low_atk_single += 1
            if classify_slot_is_oasis(sl, oasis_meta) and v is not None:
                if not is_canonical_oasis(sl.troops, v.village_id, v.name, v.tribe):
                    non_canonical_oasis += 1
                    if sl.active:
                        active_non_canonical_oasis += 1

        mixed_lists = sum(
            1 for rows in by_lid.values()
            if any(r.active for r in rows) and any(not r.active for r in rows)
        )
        disabled_writes = sum(
            1 for r in gw.action_logger.records
            if r.role != "GamePort" and r.phase == "outcome" and r.result == "ok"
            and (r.params_after or {}).get("village_id") in DISABLED_VILLAGES
        )

        per_cycle_checks.append({
            "cycle": c_idx,
            "start_all_ok": ev.ok,
            "sent": sent_cnt,
            "refused": refused_cnt,
            "mixed_lists": mixed_lists,
            "holding_active": holding_active,
            "low_atk_single": low_atk_single,
            "non_canonical_oasis": non_canonical_oasis,
            "active_non_canonical_oasis": active_non_canonical_oasis,
            "disabled_writes": disabled_writes,
            "gateway_refusals": sum(1 for r in gw.action_logger.records if r.result == "refused"),
            "writes_ok": orch_rep.writes_ok,
            "clearing_dispatched": orch_rep.clearing_dispatched,
            "cutover_status": cutover_status,
        })

        # 4. Advance simulated world by 11 minutes (660s)
        world.advance(cycle_seconds)
        # Feed new battle reports back into oasis_meta & raid_stats (like report_collector)
        from travian.v2.efficiency import DEAD_FARM_NONFULL_WINDOW, update_oasis_ewma, update_oasis_loss_cost
        for rep in world.reports[processed_reports:]:
            rxy = str(rep.get("xy") or "")
            if not rxy:
                continue
            if rep.get("is_oasis"):
                om_r = oasis_meta.get(rxy)
                oobj = world.oases.get(rxy)
                if om_r is not None:
                    if oobj is not None:
                        om_r.animals = dict(oobj.animals)
                        om_r.observed_age_hours = 0.0
                    still_clearing = any(
                        mv.kind == "clearing" and mv.target_xy == rxy and not mv.resolved_arrival
                        for mv in world.movements
                    )
                    if rep.get("kind") == "clearing" and rep.get("sword") in ("green", "yellow"):
                        om_r.clearing_verified = True
                        if not still_clearing:
                            om_r.clearing_note = ""
                        om_r.last_cleared_hours_ago = 0.0
                        om_r.last_clear_cycle = _cycle_now[0]
                    elif rep.get("kind") == "raid":
                        update_oasis_ewma(om_r, float(rep.get("kill_reward") or 0.0))
                        src_v = world.villages.get(rep.get("source_vid"))
                        lc = troop_replacement_cost(src_v.tribe if src_v else 1, rep.get("losses"))
                        update_oasis_loss_cost(om_r, float(lc))
                        if rep.get("sword") in ("red", "yellow"):
                            # Animals respawned after the previous clear. The old
                            # verification is stale, so the row must be cleared again.
                            # A raid report must not erase a clearing wave still in flight.
                            om_r.clearing_verified = False
                            if not still_clearing:
                                om_r.clearing_note = ""
                continue
            haul = float(rep.get("haul") or 0.0)
            cap = float(rep.get("carry") or 0.0)
            rs = raid_stats.get(rxy)
            if rs is None:
                rs = RaidStat(xy=rxy)
                raid_stats[rxy] = rs
            rs.n += 1
            rs.avg_haul = ((rs.avg_haul * (rs.n - 1)) + haul) / rs.n if rs.n > 1 else haul
            rs.max_haul = max(rs.max_haul, haul)
            if cap > 0:
                rs.avg_cap = ((rs.avg_cap * (rs.n - 1)) + cap) / rs.n if rs.n > 1 else cap
                if haul >= cap * 0.90:
                    rs.consecutive_full_bags += 1
                else:
                    rs.consecutive_full_bags = 0
                    rs.recent_nonfull_hauls.append(haul)
                    if len(rs.recent_nonfull_hauls) > DEAD_FARM_NONFULL_WINDOW:
                        rs.recent_nonfull_hauls = rs.recent_nonfull_hauls[-DEAD_FARM_NONFULL_WINDOW:]
            rs.last_haul = haul
            rs.last_capacity = cap
        processed_reports = len(world.reports)

    sim_hours = (cycles * cycle_seconds) / 3600.0
    oasis_clearing_total = sum(
        int(r.get("kill_reward", 0))
        for r in world.reports
        if r.get("is_oasis") and r.get("kind") == "clearing"
    )
    oasis_steady_total = sum(
        int(r.get("kill_reward", 0))
        for r in world.reports
        if r.get("is_oasis") and r.get("kind") != "clearing"
    )
    dead_yield_hr = round(world.total_raid_loot / max(1e-6, sim_hours), 1)
    oasis_steady_hr = round(oasis_steady_total / max(1e-6, sim_hours), 1)

    # Summarize final disposition of #2237 rows (especially far rows)
    final_slots = page.fetch_live_farm_lists(refresh=True)
    v16572_slots = [s for s in final_slots if s.village_id == 16572 and s.xy in orig_2237_xys]
    list_2237_open = [s for s in v16572_slots if s.active]
    list_2237_closed = [s for s in v16572_slots if not s.active]

    return {
        "mode": mode,
        "observation_simulation": {
            "source": "production_discovery_pipeline",
            "early_graduation_hours": (
                orch.observation.early_graduation_seconds / 3600.0
                if orch.observation.early_graduation_seconds is not None else None
            ),
            "early_graduation_min_nonfull": orch.observation.early_graduation_min_nonfull,
            "fallback_hours": orch.observation.duration_seconds / 3600.0,
            "observed": len(orch.observation.entries),
            "graduated": sum(1 for e in orch.observation.entries.values() if e.classified),
        },
        "discovery_runs": discovery_runs,
        "with_competitors": with_competitors,
        "competitors_count": len(world.competitors),
        "raid_stats_loaded": len(raid_stats),
        "cycles": cycles,
        "sim_hours": round(sim_hours, 2),
        "ceasefire_respawned_animals": respawned_during_ceasefire,
        "ceasefire_recovery": cf_res.__dict__,
        "total_raids_sent": world.total_raids_sent,
        "total_raids_refused": world.total_raids_refused,
        "total_raid_loot": world.total_raid_loot,
        "total_oasis_kill_reward": world.total_oasis_kill_reward,
        "oasis_clearing_yield_total": oasis_clearing_total,
        "oasis_steady_raid_yield_total": oasis_steady_total,
        "dead_farm_yield_per_hour": dead_yield_hr,
        "oasis_steady_raid_yield_per_hour": oasis_steady_hr,
        "total_steady_yield_per_hour": round(dead_yield_hr + oasis_steady_hr, 1),
        "total_yield_including_clearing_per_hour": round((world.total_raid_loot + world.total_oasis_kill_reward) / max(1e-6, sim_hours), 1),
        "total_troop_loss_cost": sum(
            troop_replacement_cost(
                (world.villages.get(r.get("source_vid")).tribe if world.villages.get(r.get("source_vid")) else 1),
                r.get("losses"),
            )
            for r in world.reports
            if r.get("losses")
        ),
        "troop_loss_cost_per_hour": round(
            sum(
                troop_replacement_cost(
                    (world.villages.get(r.get("source_vid")).tribe if world.villages.get(r.get("source_vid")) else 1),
                    r.get("losses"),
                )
                for r in world.reports
                if r.get("losses")
            ) / max(1e-6, sim_hours),
            1,
        ),
        "net_yield_per_hour": round(
            (
                world.total_raid_loot
                + world.total_oasis_kill_reward
                - sum(
                    troop_replacement_cost(
                        (world.villages.get(r.get("source_vid")).tribe if world.villages.get(r.get("source_vid")) else 1),
                        r.get("losses"),
                    )
                    for r in world.reports
                    if r.get("losses")
                )
            ) / max(1e-6, sim_hours),
            1,
        ),
        "total_troops_lost": world.total_troops_lost,
        "competitor_kills": getattr(world, "total_competitor_kills", sum(getattr(c, "kills", 0) for c in world.competitors)),
        "list_2237_final": {
            "total_tracked": len(v16572_slots),
            "open_count": len(list_2237_open),
            "closed_count": len(list_2237_closed),
            "closed_lists": sorted({s.list_name for s in list_2237_closed}),
        },
        "invariants": {
            "all_start_all_ok": all(c["start_all_ok"] for c in per_cycle_checks),
            "max_mixed_lists": max(c["mixed_lists"] for c in per_cycle_checks),
            "max_holding_active": max(c["holding_active"] for c in per_cycle_checks),
            "max_low_atk_single": max(c["low_atk_single"] for c in per_cycle_checks),
            "max_disabled_writes": max(c["disabled_writes"] for c in per_cycle_checks),
            "final_non_canonical_oasis": per_cycle_checks[-1]["non_canonical_oasis"],
            "max_active_non_canonical_oasis": max(c["active_non_canonical_oasis"] for c in per_cycle_checks),
            "cutover_completed": cutover_done,
        },
        "preflight": dict(preflight.totals),
        "per_cycle": per_cycle_checks,
    }
