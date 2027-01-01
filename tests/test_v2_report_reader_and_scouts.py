"""Scout village rule, tribe scout units, demolition mission records, KOALA holds."""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_combat import scout_unit_for_tribe
from travian.sim.game_port_adapter import SimGamePage
from travian.sim.scenarios import _seed_sim_map
from travian.sim.world import SimDeadFarm, SimVillage, TravianSimWorld
from travian.v2.discovery_pipeline import DEMOLISH_LIST, DiscoveryParams, DiscoveryPipeline
from travian.v2.models import VillageState
from travian.v2.observation import ObservationTracker
from travian.v2.patrol import V2Patrol
from travian.v2.write_gateway import WriteGateway


def _world() -> TravianSimWorld:
    world = TravianSimWorld(seed=3, start_time=1_798_722_000.0)
    world.villages[101] = SimVillage(
        village_id=101, name="08", tribe=1, x=0, y=0,
        home_troops={"t1": 400, "t4": 40}, total_troops={"t1": 400, "t4": 40},
    )
    world.villages[19599] = SimVillage(
        village_id=19599, name="12-S-2C", tribe=8, x=40, y=40,
        home_troops={"t2": 30}, total_troops={"t2": 30},
    )
    world.dead_farms["5|5"] = SimDeadFarm(
        village_id=9001, x=5, y=5, name="dead", tribe=1, player_id=700, player_name="Inactive",
        population=120,
    )
    return world


class ScoutRulesTest(unittest.TestCase):
    def test_scout_units_by_tribe(self) -> None:
        self.assertEqual(
            {t: scout_unit_for_tribe(t) for t in (1, 2, 3, 6, 7, 8)},
            {1: "t4", 2: "t4", 3: "t3", 6: "t4", 7: "t3", 8: "t2"},
        )

    def test_scouts_depart_from_dedicated_scout_village(self) -> None:
        world = _world()
        page = SimGamePage(world)
        gw = WriteGateway(page=page)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dead_farms.sqlite3"
            _seed_sim_map(db, world, day_index=0)
            pipe = DiscoveryPipeline(
                gateway=gw, observation=ObservationTracker(), data_dir=td, db_path=db,
                params=DiscoveryParams(),
                scout_config=("02:12,07:12,08:12,09:12,10:12,11:12,21:12", "12"),
            )
            villages = page.fetch_live_villages()
            summary = pipe.run(
                villages=villages, slots=page.fetch_live_farm_lists(), targets={}, oasis_meta={},
                now=world.now, scout_reports=[], raid_reports=[], demolish_reports=[],
            ).as_dict()
            self.assertIn("5|5", summary["discovered"], summary)
            self.assertGreaterEqual(summary["scouts_sent"], 2, summary)
            self.assertEqual(pipe.state["targets"]["5|5"]["scout_village_id"], 19599)
            sources = {mv.source_vid for mv in world.movements if mv.kind.startswith("scout")}
            self.assertEqual(sources, {19599})
            units = {u for mv in world.movements if mv.kind.startswith("scout") for u in mv.troops}
            self.assertEqual(units, {"t2"})


class DemolitionRecordTest(unittest.TestCase):
    def test_demolition_mission_is_persisted_and_confirmed_without_rescout(self) -> None:
        world = _world()
        world.villages[101].home_troops.update({"t4": 40, "t7": 100})
        world.villages[101].total_troops.update({"t4": 40, "t7": 100})
        page = SimGamePage(world)
        gw = WriteGateway(page=page)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dead_farms.sqlite3"
            _seed_sim_map(db, world, day_index=0)
            pipe = DiscoveryPipeline(
                gateway=gw, observation=ObservationTracker(), data_dir=td, db_path=db,
                params=DiscoveryParams(), scout_config=("", ""),
            )
            villages = page.fetch_live_villages()
            pipe.state["targets"] = {"5|5": {
                "village_id": 101, "target_village_id": 9001, "player_id": 700,
                "bucket": DEMOLISH_LIST, "discovered_at": world.now,
                "wall": 3, "residence": 0, "palace": 0,
            }}
            page.ensure_list(101, DEMOLISH_LIST)
            page.add_slot(DEMOLISH_LIST, "5|5", {"t1": 2}, False)
            pipe.run(
                villages=villages, slots=page.fetch_live_farm_lists(), targets={}, oasis_meta={},
                now=world.now, scout_reports=[], raid_reports=[], demolish_reports=[],
            )
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            rows = [dict(r) for r in conn.execute("SELECT * FROM catapult_missions WHERE note LIKE 'v2%'")]
            conn.close()
            self.assertEqual(len(rows), 1, rows)
            m = rows[0]
            self.assertEqual((m["target_x"], m["target_y"]), (5, 5))
            self.assertIn("wave=1", m["note"])
            self.assertGreater(float(m["eta_at"]), float(m["sent_at"]))
            self.assertEqual(m["status"], "in_flight")

            # Before the result arrives, no re-scout is sent and no second wave goes out.
            before = len(world.movements)
            pipe.run(
                villages=villages, slots=page.fetch_live_farm_lists(), targets={}, oasis_meta={},
                now=float(m["eta_at"]) + 1800, scout_reports=[], raid_reports=[], demolish_reports=[],
            )
            self.assertEqual(len(world.movements), before)
            self.assertEqual(pipe.state["targets"]["5|5"]["bucket"], DEMOLISH_LIST)

            pipe.run(
                villages=villages, slots=page.fetch_live_farm_lists(), targets={}, oasis_meta={},
                now=world.now + 8 * 3600, scout_reports=[], raid_reports=[],
                demolish_reports=[{"id": "d1", "xy": "5|5", "building": "wall", "result_level": 0, "at": world.now + 1}],
            )
            self.assertEqual(pipe.state["targets"]["5|5"]["bucket"], "觀察效率羊單")


class KoalaPatrolTest(unittest.TestCase):
    def test_koala_hold_is_listed_by_patrol(self) -> None:
        rep = V2Patrol().check(
            send_history=[], slots=[], villages={}, targets={},
            koala_held={"9|9": {"wall": 2, "residence": 1, "palace": 0}},
        )
        codes = [f.code for f in rep.findings]
        self.assertIn("koala_held_not_demolished", codes)


if __name__ == "__main__":
    unittest.main()
