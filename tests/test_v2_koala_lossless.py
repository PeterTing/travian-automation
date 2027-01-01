"""Fortified KOALA raids without losses, and demolition timeout fallback."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.sim.game_port_adapter import SimGamePage
from travian.sim.scenarios import _seed_sim_map
from travian.sim.world import SimDeadFarm, SimVillage, TravianSimWorld
from travian.v2.discovery_pipeline import DEMOLISH_LIST, DiscoveryParams, DiscoveryPipeline, PENDING_LIST
from travian.v2.koala import KOALA_ADMITTED, KOALA_HELD, is_lossless, solve_koala
from travian.v2.list_organizer import ListOrganizer
from travian.v2.observation import ObservationTracker
from travian.v2.patrol import V2Patrol
from travian.v2.write_gateway import RuleViolationError, WriteGateway


class KoalaLosslessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        td = self.tmp.name
        self.world = TravianSimWorld(seed=3, start_time=1_798_722_000.0)
        troops = {"t1": 300, "t4": 40, "t5": 80, "t6": 40}
        self.world.villages[101] = SimVillage(
            village_id=101, name="08", tribe=1, x=0, y=0,
            home_troops=dict(troops), total_troops=dict(troops),
        )
        self.world.dead_farms["5|5"] = SimDeadFarm(
            village_id=9001, x=5, y=5, name="dead", tribe=1, player_id=700,
            player_name="Inactive", population=120, alliance_name="KOALA", wall_level=3,
        )
        self.page = SimGamePage(self.world)
        self.gw = WriteGateway(page=self.page)
        self.db = Path(td) / "dead_farms.sqlite3"
        _seed_sim_map(self.db, self.world, day_index=0)
        self.obs = ObservationTracker()
        self.pipe = self.new_pipe()
        self.counter = 0

    def new_pipe(self) -> DiscoveryPipeline:
        return DiscoveryPipeline(
            gateway=self.gw, observation=self.obs, data_dir=self.tmp.name, db_path=self.db,
            params=DiscoveryParams(), scout_config=("", ""),
        )

    def row(self):
        return next((s for s in self.page.fetch_live_farm_lists(refresh=True) if s.xy == "5|5"), None)

    def run_pipe(self, *, scouts=(), raids=(), demol=(), offset=0.0, now=None):
        villages = self.page.fetch_live_villages()
        return self.pipe.run(
            villages=villages, slots=self.page.fetch_live_farm_lists(refresh=True),
            targets={}, oasis_meta={},
            now=self.world.now + offset if now is None else now,
            scout_reports=list(scouts), raid_reports=list(raids), demolish_reports=list(demol),
        ).as_dict()

    def scout(self, mode, *, wall=3, residence=0, defenders=None, resources=100000, offset=1.0):
        self.counter += 1
        return {
            "id": f"s{self.counter}", "xy": "5|5", "mode": mode, "scout_died": False,
            "has_defenders": bool(defenders), "defenders": dict(defenders or {}),
            "wall": wall, "residence": residence, "palace": 0,
            "max_res": resources if mode == "resources" else None,
            "at": self.world.now + offset,
        }

    def initial(self, **kwargs) -> dict:
        self.pipe.state["targets"] = {"5|5": {
            "village_id": 101, "target_village_id": 9001, "player_id": 700,
            "bucket": PENDING_LIST, "discovered_at": self.world.now,
            "defense": None, "resources": None,
        }}
        self.page.ensure_list(101, PENDING_LIST)
        self.page.add_slot(PENDING_LIST, "5|5", {"t1": 2}, False)
        self.pipe.scouter.enqueue_candidate("5|5")
        return self.run_pipe(
            scouts=[self.scout("defense", **{k: v for k, v in kwargs.items() if k != "resources"}),
                    self.scout("resources", resources=kwargs.get("resources", 100000))],
            offset=2,
        )

    def test_solver_accounts_for_wall_residence_and_defenders(self) -> None:
        available = {"t1": 300, "t3": 0, "t5": 80, "t6": 40}
        base = {"defender_tribe": 1, "wall": 1, "residence": 0, "defenders": {}}
        low = solve_koala(1, available, base)[0]
        high_d = {"defender_tribe": 1, "wall": 5, "residence": 5, "has_defenders": True, "defenders": {"t2": 2}}
        high = solve_koala(1, available, high_d)
        self.assertTrue(is_lossless(1, low, base))
        self.assertTrue(high)
        for c in high:
            self.assertTrue(is_lossless(1, c, high_d))
            for u, n in c.items():
                self.assertLessEqual(n, available.get(u, 0))
                if u == "t1":
                    self.assertGreaterEqual(n, 2)
        self.assertFalse(is_lossless(1, low, high_d))

    def test_mixed_units_when_no_single_unit_is_enough(self) -> None:
        d = {"defender_tribe": 1, "wall": 3, "residence": 3, "defenders": {}}
        single = solve_koala(1, {"t5": 100}, d)[0]["t5"]
        single6 = solve_koala(1, {"t6": 100}, d)[0]["t6"]
        if single > 1 and single6 > 1:
            available = {"t5": single - 1, "t6": single6 - 1}
            result = solve_koala(1, available, d)
            self.assertTrue(result)
            self.assertEqual(set(result[0]), {"t5", "t6"})
            self.assertTrue(is_lossless(1, result[0], d))

    def test_efficient_target_goes_to_efficiency_list_without_demolition(self) -> None:
        summary = self.initial(defenders={"t1": 1})
        self.assertEqual(summary["errors"], [])
        info = self.pipe.state["targets"]["5|5"]
        self.assertEqual(info["bucket"], KOALA_ADMITTED, summary)
        row = self.row()
        self.assertTrue(row.list_name.startswith("v2-dead-"), row)
        self.assertTrue(row.active)
        self.assertNotIn("5|5", summary["koala_held"])
        self.assertTrue(is_lossless(1, row.troops, info["koala"]["defense"]))
        self.assertEqual(info["koala"]["defense"]["defenders"], {"t1": 1})
        self.assertFalse(any(m.kind == "demolish" for m in self.world.movements))

        org = ListOrganizer(mode="same_unit")
        self.pipe.bind_koala_organizer(org)
        plan = org.organize(
            villages=self.page.fetch_live_villages(),
            slots=self.page.fetch_live_farm_lists(refresh=True),
            targets={}, oasis_meta={}, raid_stats={},
        )
        planned = [r for vp in plan.villages.values() for pl in vp.lists for r in pl.rows if r.xy == "5|5"]
        self.assertEqual(len(planned), 1)
        for u, n in info["koala"]["minimum"].items():
            self.assertGreaterEqual(planned[0].troops.get(u, 0), n)

        village = self.page.fetch_live_villages()[101]
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops(
                "ListOrganizer", list_name=row.list_name, xy="5|5",
                troops={"t1": 1}, village=village,
            )
        minimum = info["koala"]["minimum"]
        # Replace with a different composition below the required floor.
        replacement = {"t1": 2}
        if all(replacement.get(u, 0) >= n for u, n in minimum.items()):
            self.fail("test setup did not require a stronger force")
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops(
                "ListOrganizer", list_name=row.list_name, xy="5|5",
                troops=replacement, village=village,
            )

        reloaded = self.new_pipe()
        self.assertEqual(reloaded.state["targets"]["5|5"]["koala"]["minimum"], minimum)

    def test_low_efficiency_stays_held_with_reason(self) -> None:
        summary = self.initial(wall=1, resources=0)
        self.assertEqual(self.pipe.state["targets"]["5|5"]["bucket"], KOALA_HELD, summary)
        self.assertIn("5|5", summary["koala_held"])
        self.assertEqual(summary["koala_held"]["5|5"]["reason"], "koala_efficiency_below_list_threshold")
        self.assertFalse(self.row().active)
        self.assertFalse(any(m.kind == "demolish" for m in self.world.movements))

    def test_insufficient_troops_stays_held(self) -> None:
        self.world.villages[101].home_troops = {"t1": 2, "t4": 40}
        self.world.villages[101].total_troops = {"t1": 2, "t4": 40}
        summary = self.initial(wall=10, residence=10)
        self.assertEqual(
            summary["koala_held"]["5|5"]["reason"],
            "koala_insufficient_troops_for_lossless_raid",
            summary,
        )
        self.assertFalse(self.row().active)

    def test_rescout_recalculates_floor(self) -> None:
        self.initial(wall=1)
        before = dict(self.pipe.state["targets"]["5|5"]["koala"]["minimum"])
        self.run_pipe(scouts=[self.scout("defense", wall=8, residence=3, offset=10)], offset=11)
        info = self.pipe.state["targets"]["5|5"]
        self.assertEqual(info["koala"]["defense"]["wall"], 8)
        self.assertNotEqual(info["koala"]["minimum"], before)
        if info["bucket"] == KOALA_ADMITTED:
            self.assertTrue(is_lossless(1, self.row().troops, info["koala"]["defense"]))

    def test_loss_is_patrol_error_and_triggers_rescout(self) -> None:
        self.initial(wall=3)
        raid = {
            "id": "r1", "xy": "5|5", "haul": 0, "carry": 100, "troops": 2,
            "sword": "yellow", "losses": {"t5": 1}, "at": self.world.now + 20,
        }
        self.run_pipe(raids=[raid], offset=21)
        self.assertFalse(self.row().active)
        k = self.pipe.state["targets"]["5|5"]["koala"]
        self.assertTrue(k["waiting_scout"])
        self.assertEqual(k["scout_sent_at"], self.world.now + 21)

        patrol = V2Patrol().check(
            send_history=[], slots=self.page.fetch_live_farm_lists(refresh=True),
            villages=self.page.fetch_live_villages(), targets={},
            discovery_state_path=str(self.pipe.state_path),
            koala_held={},
        )
        found = [f for f in patrol.errors if f.code == "koala_troop_loss"]
        self.assertTrue(found, patrol.findings)

        self.run_pipe(scouts=[self.scout("defense", wall=6, residence=2, offset=30)], offset=31)
        info = self.pipe.state["targets"]["5|5"]
        self.assertFalse(info["koala"]["waiting_scout"])
        self.assertEqual(info["koala"]["defense"]["wall"], 6)
        self.assertEqual(info["bucket"], KOALA_ADMITTED, self.pipe.state.get("koala_held"))
        self.assertTrue(is_lossless(1, self.row().troops, info["koala"]["defense"]))

    def test_unknown_defenders_are_held(self) -> None:
        summary = self.initial(defenders={"t11": 1})
        self.assertEqual(summary["koala_held"]["5|5"]["reason"], "koala_unknown_defenders")
        self.assertFalse(self.row().active)


class DemolitionTimeoutTest(unittest.TestCase):
    def test_timeout_rescouts_defense_ignoring_cooldown(self) -> None:
        world = TravianSimWorld(seed=3, start_time=1_798_722_000.0)
        troops = {"t1": 400, "t4": 40, "t7": 100}
        world.villages[101] = SimVillage(
            village_id=101, name="08", tribe=1, x=0, y=0,
            home_troops=dict(troops), total_troops=dict(troops),
        )
        world.dead_farms["5|5"] = SimDeadFarm(
            village_id=9001, x=5, y=5, name="dead", tribe=1, player_id=700,
            player_name="Inactive", population=120, wall_level=3,
        )
        page = SimGamePage(world)
        gw = WriteGateway(page=page)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dead_farms.sqlite3"
            _seed_sim_map(db, world, day_index=0)

            def make():
                return DiscoveryPipeline(
                    gateway=gw, observation=ObservationTracker(), data_dir=td, db_path=db,
                    params=DiscoveryParams(), scout_config=("", ""),
                )

            pipe = make()
            pipe.state["targets"] = {"5|5": {
                "village_id": 101, "target_village_id": 9001, "player_id": 700,
                "bucket": DEMOLISH_LIST, "discovered_at": world.now,
                "wall": 3, "residence": 0, "palace": 0,
            }}
            page.ensure_list(101, DEMOLISH_LIST)
            page.add_slot(DEMOLISH_LIST, "5|5", {"t1": 2}, False)

            def run(at, scouts=()):
                return pipe.run(
                    villages=page.fetch_live_villages(), slots=page.fetch_live_farm_lists(refresh=True),
                    targets={}, oasis_meta={}, now=at, scout_reports=list(scouts),
                    raid_reports=[], demolish_reports=[],
                ).as_dict()

            def scouts_sent():
                return [m for m in world.movements if m.kind.startswith("scout")]

            run(world.now)
            conn = sqlite3.connect(db)
            eta = float(conn.execute("SELECT eta_at FROM catapult_missions").fetchone()[0])
            conn.close()

            run(eta + 3600)
            self.assertEqual(len(scouts_sent()), 0)

            rec = pipe.scouter.enqueue_candidate("5|5")
            rec.last_def_scout_at = eta + 3600
            run(eta + 3601)
            self.assertEqual(len(scouts_sent()), 1)
            self.assertEqual(scouts_sent()[0].kind, "scout_def")

            pipe = make()  # persisted timeout survives restart
            run(eta + 3700)
            self.assertEqual(len(scouts_sent()), 1)

            old = {
                "id": "old", "xy": "5|5", "mode": "defense", "wall": 0,
                "residence": 0, "palace": 0, "at": eta,
            }
            run(eta + 3800, [old])
            self.assertEqual(pipe.state["targets"]["5|5"]["bucket"], DEMOLISH_LIST)

            fresh = dict(old, id="fresh", at=eta + 3900)
            run(eta + 3901, [fresh])
            self.assertEqual(pipe.state["targets"]["5|5"]["bucket"], "觀察效率羊單")
            conn = sqlite3.connect(db)
            status, level = conn.execute("SELECT status, result_level FROM catapult_missions").fetchone()
            conn.close()
            self.assertEqual((status, level), ("completed", 0))


if __name__ == "__main__":
    unittest.main()
