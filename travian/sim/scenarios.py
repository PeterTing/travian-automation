"""End-to-end simulation scenarios: Ceasefire Recovery + 12+ cycles + design comparisons."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from travian.sim.competitors import analyze_oasis_cache, infer_competitors_from_map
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
from travian.v2.models import OasisMeta, TargetRecord
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    canonical_oasis_troops,
    classify_slot_is_oasis,
    clean_troops,
    is_canonical_oasis,
    is_holding_list_name,
)
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway


def build_world_from_real_snapshot(
    baseline_json: str | Path,
    vm_samples_json: str | Path,
    oasis_cache_db: str | Path,
    *,
    with_competitors: bool = True,
    seed: int = 20261231,
) -> tuple[TravianSimWorld, dict[str, TargetRecord], dict[str, OasisMeta]]:
    """Build a high-fidelity TravianSimWorld from the real 2026-12-31 baseline & map.sql."""
    base = json.loads(Path(baseline_json).read_text(encoding="utf-8"))
    samples = json.loads(Path(vm_samples_json).read_text(encoding="utf-8"))
    vmap = {int(v["village_id"]): v for v in samples.get("villages_map", [])}
    vmap_by_xy = {f"{int(v['x'])}|{int(v['y'])}": v for v in samples.get("villages_map", [])}

    world = TravianSimWorld(seed=seed)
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
                    oasis_meta[xy] = OasisMeta(xy=xy, oasis_type=otype)
            else:
                if xy not in world.dead_farms:
                    mv = vmap_by_xy.get(xy)
                    pid = int(mv["player_id"]) if mv else next_df_id
                    pname = str(mv["player_name"]) if mv else f"Dead-{xy}"
                    aid = int(mv["alliance_id"] or 0) if mv else 0
                    aname = str(mv["alliance_name"] or "") if mv else ""
                    pop = int(mv["population"] or 250) if mv else 250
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
                    targets[xy] = TargetRecord(
                        xy=xy, x=x, y=y, village_id=int(mv["village_id"]) if mv else next_df_id,
                        player_id=pid,
                        alliance_id=aid, alliance_name=aname,
                        is_natars=(pid == 1),
                    )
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

    return world, targets, oasis_meta


def run_ceasefire_and_cycles_simulation(
    baseline_json: str | Path,
    vm_samples_json: str | Path,
    oasis_cache_db: str | Path,
    *,
    mode: str = "same_unit",
    cycles: int = 12,
    cycle_seconds: float = 660.0,
    with_competitors: bool = True,
    ledger_path: str | Path | None = None,
    cutover_batch_rows: int = 25,
    seed: int = 20261231,
) -> dict[str, Any]:
    """Run full Ceasefire Recovery + N cycles (11 min each) and verify every invariant per cycle."""
    world, targets, oasis_meta = build_world_from_real_snapshot(
        baseline_json, vm_samples_json, oasis_cache_db,
        with_competitors=with_competitors, seed=seed,
    )
    # Simulate 4 hours of ceasefire animal respawn
    respawned_during_ceasefire = world.simulate_ceasefire_respawn(hours=4.0)

    page = SimGamePage(world)
    gw = WriteGateway(page=page)
    org = ListOrganizer(mode=mode)  # type: ignore[arg-type]
    orch = V2Orchestrator(
        organizer=org,
        gateway=gw,
        cycle_budget_s=420.0,
        max_clearing_per_cycle=20,
        shadow_mode=False,
    )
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
    cutover_done = False

    for c_idx in range(1, cycles + 1):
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

        # 1. Run V2Orchestrator cycle (reorganize, clearing queue, quarantine)
        villages = page.fetch_live_villages()
        slots = page.fetch_live_farm_lists(refresh=True)
        orch_rep = orch.run_cycle(
            villages=villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            raid_stats={},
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
            "disabled_writes": disabled_writes,
            "gateway_refusals": sum(1 for r in gw.action_logger.records if r.result == "refused"),
            "writes_ok": orch_rep.writes_ok,
            "clearing_dispatched": orch_rep.clearing_dispatched,
            "cutover_status": cutover_status,
        })

        # 4. Advance simulated world by 11 minutes (660s)
        world.advance(cycle_seconds)

    sim_hours = (cycles * cycle_seconds) / 3600.0
    total_income = world.total_raid_loot + world.total_oasis_kill_reward
    return {
        "mode": mode,
        "with_competitors": with_competitors,
        "competitors_count": len(world.competitors),
        "competitor_animals_stolen": sum(c.animals_stolen for c in world.competitors),
        "cycles": cycles,
        "sim_hours": round(sim_hours, 2),
        "respawned_during_ceasefire": respawned_during_ceasefire,
        "ceasefire_recovery": {
            "active_oases_checked": cf_res.active_oases_checked,
            "clearing_dispatched": cf_res.clearing_dispatched,
            "oases_kept_active_cleared": cf_res.oases_kept_active_cleared,
            "oases_deactivated_for_queue": cf_res.oases_deactivated_for_queue,
            "disabled_skipped": cf_res.disabled_skipped,
        },
        "total_raid_loot": world.total_raid_loot,
        "total_oasis_kill_reward": world.total_oasis_kill_reward,
        "total_income": total_income,
        "est_res_per_hour": round(total_income / sim_hours, 1) if sim_hours > 0 else 0.0,
        "oasis_res_per_hour": round(world.total_oasis_kill_reward / sim_hours, 1) if sim_hours > 0 else 0.0,
        "dead_farm_res_per_hour": round(world.total_raid_loot / sim_hours, 1) if sim_hours > 0 else 0.0,
        "total_raids_sent": world.total_raids_sent,
        "total_raids_refused": world.total_raids_refused,
        "total_troops_lost": world.total_troops_lost,
        "total_clearing_sent": world.total_clearing_sent,
        "cutover_done": cutover_done,
        "final_cycle": per_cycle_checks[-1] if per_cycle_checks else {},
        "per_cycle": per_cycle_checks,
    }
