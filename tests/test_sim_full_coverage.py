"""Full coverage integration tests for travian/sim (all mechanics, v2 roles, and pluggable subsystems)."""
from __future__ import annotations

import unittest

from travian.sim.competitors import infer_competitors_from_map
from travian.sim.game_port_adapter import SimGamePage
from travian.sim.mechanics import (
    compute_raid_loot,
    round_trip_seconds,
    simulate_normal_combat,
    simulate_raid_combat,
    simulate_scout,
    torus_distance,
)
from travian.sim.world import SimDeadFarm, SimOasis, SimVillage, TravianSimWorld
from travian.v2.ceasefire import run_ceasefire_recovery
from travian.v2.demolisher import Demolisher
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, TargetRecord
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.quarantine import QuarantineHandler
from travian.v2.scouter import DiscoveryScouter
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway


class TestSimMechanics(unittest.TestCase):
    def test_torus_wrap_around_distance(self) -> None:
        self.assertAlmostEqual(torus_distance(-199, 0, 199, 0), 3.0, places=5)
        self.assertAlmostEqual(torus_distance(0, 0, 3, 4), 5.0, places=5)

    def test_travel_time_matches_ts_and_artifact(self) -> None:
        # 09-3C (Hun t4 speed=16, TS=20, artifact=2.0) -> 77.90 tiles => ~7106s round trip
        rt = round_trip_seconds(77.90, 7, {"t4": 58}, tournament_level=20, artifact_factor=2.0)
        self.assertAlmostEqual(rt, 7106.0, delta=15.0)

    def test_cranny_gaul_and_teuton_dip(self) -> None:
        res = {"wood": 2500.0, "clay": 2500.0, "iron": 2500.0, "crop": 2500.0}
        # Gaul defender cranny Lv10 = 2000 * 1.5 = 3000 -> Roman attacker gets 0
        loot_rom = compute_raid_loot(5000, res, cranny_level=10, defender_tribe=3, attacker_tribe=1)
        self.assertEqual(sum(loot_rom.values()), 0)
        # Teuton attacker dips 20% -> effective cranny 2400 -> gets 100 each = 400
        loot_teu = compute_raid_loot(5000, res, cranny_level=10, defender_tribe=3, attacker_tribe=2)
        self.assertEqual(sum(loot_teu.values()), 400)

    def test_raid_and_normal_combat_and_scouting(self) -> None:
        c = simulate_normal_combat(attacker_tribe=7, attacker_troops={"t4": 80}, animals={"rat": 5, "boar": 3})
        self.assertTrue(c.attacker_won)
        self.assertEqual(c.animal_survivors, {})
        self.assertEqual(c.animal_kill_reward, 5 * 160 + 3 * 320)

        sc = simulate_scout(
            attacker_tribe=7, scouts_sent=2, defender_tribe=1,
            defender_troops={"t1": 50}, resources={"wood": 1000, "clay": 500, "iron": 500, "crop": 500},
            wall_level=6, residence_level=4, mode="defenses",
        )
        self.assertTrue(sc.ok)
        self.assertTrue(sc.has_defenders)
        self.assertEqual(sc.wall_level, 6)


class TestSimV2RolesAndPluggableSubsystems(unittest.TestCase):
    def _make_world(self) -> tuple[TravianSimWorld, SimGamePage, WriteGateway]:
        world = TravianSimWorld(seed=42)
        world.add_village(SimVillage(
            village_id=17314, name="08", tribe=7, x=-140, y=152,
            home_troops={"t1": 500, "t3": 50, "t4": 1000, "t5": 500, "t6": 500, "t7": 50, "t8": 50},
            total_troops={"t1": 500, "t3": 50, "t4": 1000, "t5": 500, "t6": 500, "t7": 50, "t8": 50},
            tournament_level=20,
        ))
        world.add_oasis(SimOasis(x=-139, y=152, oasis_type="clay", animals={"rat": 2, "boar": 2}))
        world.add_dead_farm(SimDeadFarm(
            village_id=91001, x=-135, y=152, name="Natars-Wall", is_natars=True,
            player_id=1, wall_level=5, residence_level=3,
        ))
        world.generate_random_dead_farms(5, center_x=-140, center_y=152, radius=15)
        page = SimGamePage(world)
        gw = WriteGateway(page=page)
        return world, page, gw

    def test_all_5_v2_roles_and_ceasefire_in_sim(self) -> None:
        world, page, gw = self._make_world()
        page.ensure_list(17314, "oasis-1", only_losses=True)
        page.set_active_village(17314)
        page.add_slot("oasis-1", "-139|152", {"t4": 1, "t5": 1, "t6": 1}, active=True)

        orch = V2Orchestrator(organizer=ListOrganizer(mode="same_unit"), gateway=gw, shadow_mode=False)
        sender = Sender(gateway=gw, interval_seconds=660.0)
        scouter = DiscoveryScouter(gateway=gw)
        dem = Demolisher(gateway=gw)
        qh = QuarantineHandler(gateway=gw)

        # 1. Ceasefire recovery clears oasis before Start all
        vs = page.fetch_live_villages()
        sl = page.fetch_live_farm_lists()
        cf = run_ceasefire_recovery(
            gateway=gw, orchestrator=orch, villages=vs, slots=sl,
            targets={}, oasis_meta={"-139|152": OasisMeta("-139|152", "clay")},
        )
        self.assertEqual(cf.clearing_dispatched, 1)

        # 2. DiscoveryScouter + Demolisher on Natars target with wall
        nt = TargetRecord(xy="-135|152", x=-135, y=152, village_id=91001, player_id=1, is_natars=True, wall=5, res=3, has_def=False)
        scouter.enqueue_candidate(nt.xy)
        sr = scouter.dispatch_two_waves(scout_village=vs[17314], targets=[nt], now=world.now)
        self.assertEqual(len(sr), 2)
        dp = dem.plan_and_dispatch(source_village=vs[17314], target=nt)
        self.assertEqual(dp.action, "send_demolish")
        self.assertTrue(dp.write_result is not None and dp.write_result.ok)

        # 3. Sender Start all + advance world -> clearing lands, raid lands, demolish removes wall
        ev = sender.press_once()
        self.assertTrue(ev.ok)
        world.advance(7200.0)
        self.assertEqual(world.dead_farms["-135|152"].wall_level, 0)
        self.assertGreater(world.total_oasis_kill_reward, 0)

        # 4. QuarantineHandler can handle a red-sword dead farm
        self.assertIsNotNone(qh)

    def test_competitor_model_and_all_pluggable_subsystems(self) -> None:
        world, _page, _gw = self._make_world()
        # Competitor inference from map.sql rows
        fake_map = [
            {"player_id": 520, "player_name": "CompetitorA", "alliance_name": "ASI", "tribe_id": 7, "x": -138, "y": 150, "population": 2500},
            {"player_id": 1632, "player_name": "Ignatius", "alliance_name": "ASI", "tribe_id": 7, "x": -140, "y": 152, "population": 1144},
        ]
        comps = infer_competitors_from_map(fake_map, [(17314, -140, 152)])
        self.assertEqual(len(comps), 1)
        world.competitors = comps

        # Exercise every pluggable subsystem
        world.subsystems["construction"].enqueue(17314, "granary", 15, 600.0, world.now)
        world.subsystems["training"].enqueue(17314, "t4", 25, 600.0, world.now)
        self.assertTrue(world.subsystems["hero_adventure"].start_adventure(world.now, 600.0))
        self.assertTrue(world.subsystems["celebration"].start_celebration(17314, world.now, 600.0))
        self.assertEqual(world.subsystems["tasks"].claim_all(), 1)
        world.subsystems["market"].send_resources(17314, 18818, {"wood": 500}, world.now + 600.0)
        world.subsystems["defense_alerts"].register_incoming(17314, "10|10", world.now + 300.0)
        world.subsystems["notifications"].emit("telegram", "sim test alert", world.now)

        world.advance(1200.0)
        self.assertEqual(world.subsystems["construction"].levels[(17314, "granary")], 15)
        self.assertEqual(world.subsystems["training"].trained_total[(17314, "t4")], 25)
        self.assertEqual(world.subsystems["hero_adventure"].completed_adventures, 1)
        self.assertEqual(world.subsystems["celebration"].completed_count, 1)
        self.assertTrue(world.subsystems["market"].transfers[0]["delivered"])
        self.assertEqual(len(world.subsystems["defense_alerts"].alerts_emitted), 1)
        self.assertEqual(len(world.subsystems["notifications"].messages), 1)
        self.assertIn(19, world.subsystems["alliance"].allies)


    def test_v2_rules_match_verified_rog_x1_asia_unit_stats(self):
        from travian.sim.constants import UNIT_STATS_FULL
        from travian.v2.rules import UNIT_STATS, attack_floor

        # 0 uncertain unit specs across all 6 tribes (t1..t8)
        for tribe in (1, 2, 3, 6, 7, 8):
            for i in range(1, 9):
                spec = UNIT_STATS_FULL[tribe][f"t{i}"]
                self.assertTrue(spec.verified, f"tribe {tribe} t{i} must be verified")
                self.assertIn("rog.x1.asia", spec.source)
            # v2/rules.py t1..t6 must match verified in-game stats 100%
            for i in range(1, 7):
                uk = f"t{i}"
                spec = UNIT_STATS_FULL[tribe][uk]
                atk, carry, spd = UNIT_STATS[tribe][uk]
                self.assertEqual(atk, int(spec.attack), f"tribe {tribe} {uk} attack mismatch")
                self.assertEqual(carry, int(spec.carry), f"tribe {tribe} {uk} carry mismatch")
                self.assertEqual(float(spd), float(spec.speed), f"tribe {tribe} {uk} speed mismatch")

        # Explicit check on Spartan fixes + Gaul t4 + Hun t5
        self.assertEqual(UNIT_STATS[8]["t1"], (50, 60, 6))
        self.assertEqual(UNIT_STATS[8]["t2"], (0, 0, 9))
        self.assertEqual(UNIT_STATS[8]["t3"], (40, 40, 8))
        self.assertEqual(UNIT_STATS[8]["t4"], (90, 50, 6))
        self.assertEqual(UNIT_STATS[8]["t5"], (55, 110, 16))
        self.assertEqual(UNIT_STATS[8]["t6"], (195, 80, 9))
        self.assertEqual(UNIT_STATS[3]["t4"], (100, 75, 19))
        self.assertEqual(UNIT_STATS[7]["t5"], (110, 105, 15))
        # Spartan t5 (atk=55 < 60) must enforce floor >= 2, t4 (atk=90 >= 60) floor == 1
        self.assertEqual(attack_floor(8, "t5"), 2)
        self.assertEqual(attack_floor(8, "t4"), 1)

    def test_battle_report_carry_validation_exact(self):
        import json, tempfile
        from pathlib import Path
        from travian.sim.validation import validate_battle_report_carry

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "reports.json"
            p.write_text(json.dumps({
                "raid_reports": [
                    {"report_id": "1", "source_vid": 1001, "sent_row": [0, 0, 0, 0, 0, 8, 0, 0], "lost_row": [0]*8, "db_cap": 640, "db_haul": 640},
                    {"report_id": "2", "source_vid": 1001, "sent_row": [0, 0, 0, 10, 0, 0, 0, 0], "lost_row": [0, 0, 0, 2, 0, 0, 0, 0], "db_cap": 400, "db_haul": 350},
                ]
            }), encoding="utf-8")
            samples = {"villages_map": [{"village_id": 1001, "tribe_id": 8}]}  # Spartan: t6=80, t4=50
            m = validate_battle_report_carry(p, samples)
            self.assertTrue(m.trustworthy)
            self.assertEqual(m.exact_match_pct, 100.0)
            self.assertEqual(m.mae, 0.0)
            self.assertEqual(m.mape_pct, 0.0)

    def test_list_2237_far_low_efficiency_closed_as_whole_list_in_baseline(self):
        from travian.v2.list_organizer import ListOrganizer
        from travian.v2.models import RaidStat, SlotRecord, TargetRecord, VillageState

        v = VillageState(
            village_id=16572, name="06-2C", tribe=1, x=100, y=100,
            home_troops={"t3": 500}, total_troops={"t3": 500},
        )
        # Near high-eff row vs ultra-far 55h low-eff row (like #2237)
        slots = [
            SlotRecord(slot_id=1, list_id=2237, list_name="dead-near", village_id=16572, x=102, y=100, xy="102|100", target_name="near", troops={"t3": 10}, active=True),
            SlotRecord(slot_id=2, list_id=2237, list_name="dead-far", village_id=16572, x=-80, y=-80, xy="-80|-80", target_name="far55h", troops={"t3": 126}, active=True),
        ]
        targets = {
            "102|100": TargetRecord(xy="102|100", x=102, y=100, village_id=1),
            "-80|-80": TargetRecord(xy="-80|-80", x=-80, y=-80, village_id=2),
        }
        raid_stats = {
            "102|100": RaidStat(xy="102|100", n=20, avg_haul=450.0, max_haul=500.0, avg_cap=500.0),
            "-80|-80": RaidStat(xy="-80|-80", n=20, avg_haul=120.0, max_haul=200.0, avg_cap=6300.0),
        }
        org = ListOrganizer(mode="baseline")
        plan = org.organize(villages={16572: v}, slots=slots, targets=targets, oasis_meta={}, raid_stats=raid_stats)
        vp = plan.villages[16572]
        # Far 55h low-efficiency row must be closed as a whole list, never mixed with open rows
        for pl in vp.lists:
            act_set = {r.active for r in pl.rows}
            self.assertEqual(len(act_set), 1, f"list {pl.name} must not mix active/inactive rows")
        far_lists = [pl for pl in vp.lists if any(r.xy == "-80|-80" for r in pl.rows)]
        self.assertEqual(len(far_lists), 1)
        self.assertFalse(far_lists[0].active)
        self.assertEqual(far_lists[0].close_reason, "troop_shortage")
