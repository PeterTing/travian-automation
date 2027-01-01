"""End-to-end: map.sql diff -> 待偵查 -> scouts -> observation -> graduated, open farm-list row.

Uses the production DiscoveryPipeline and V2Orchestrator through a simulated GamePort.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.sim.game_port_adapter import SimGamePage
from travian.sim.scenarios import _seed_sim_map, _sim_reports
from travian.sim.world import SimDeadFarm, SimVillage, TravianSimWorld
from travian.v2.discovery_pipeline import DiscoveryParams, DiscoveryPipeline, OBSERVATION_LIST, PENDING_LIST
from travian.v2.list_organizer import ListOrganizer
from travian.v2.observation import ObservationTracker
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway


def _world() -> TravianSimWorld:
    world = TravianSimWorld(seed=7, start_time=1_798_722_000.0)
    world.villages[101] = SimVillage(
        village_id=101, name="08", tribe=1, x=0, y=0,
        home_troops={"t1": 400, "t4": 40}, total_troops={"t1": 400, "t4": 40},
    )
    world.dead_farms["5|5"] = SimDeadFarm(
        village_id=9001, x=5, y=5, name="dead", tribe=1, player_id=700, player_name="Inactive",
        population=120, wall_level=0, residence_level=0, defenders={},
    )
    return world


class DiscoveryEndToEndTest(unittest.TestCase):
    def test_map_diff_reaches_open_efficiency_list(self) -> None:
        world = _world()
        page = SimGamePage(world)
        gw = WriteGateway(page=page)
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dead_farms.sqlite3"
            obs = ObservationTracker(store_path=Path(td) / "obs.json")
            pipe = DiscoveryPipeline(
                gateway=gw, observation=obs, data_dir=td, db_path=db,
                params=DiscoveryParams(inactive_days=3, max_distance=100, min_population=10),
            )
            org = ListOrganizer(mode="same_unit")
            orch = V2Orchestrator(
                organizer=org, gateway=gw, observation=obs, shadow_mode=False, cycle_budget_s=120,
                wall_clock=lambda: world.now,
            )
            sender = Sender(gateway=gw, interval_seconds=660)
            targets: dict = {}
            oasis_meta: dict = {}
            raid_stats: dict = {}

            def cycle(day: int) -> dict:
                _seed_sim_map(db, world, day_index=day)
                villages = page.fetch_live_villages()
                slots = page.fetch_live_farm_lists(refresh=True)
                scouts, raids, demol = _sim_reports(world)
                summary = pipe.run(
                    villages=villages, slots=slots, targets=targets, oasis_meta=oasis_meta,
                    now=world.now, scout_reports=scouts, raid_reports=raids, demolish_reports=demol,
                ).as_dict()
                org.observation_pins = pipe.observation_pins()
                villages = page.fetch_live_villages()
                slots = page.fetch_live_farm_lists(refresh=True)
                orch.run_cycle(villages=villages, slots=slots, targets=targets, oasis_meta=oasis_meta, raid_stats=raid_stats)
                sender.press_once()
                world.advance(660)
                return summary

            first = cycle(0)
            self.assertIn("5|5", first["discovered"], first)
            slots = page.fetch_live_farm_lists(refresh=True)
            row = next(s for s in slots if s.xy == "5|5")
            self.assertEqual(row.list_name, PENDING_LIST)
            self.assertFalse(row.active)
            self.assertGreaterEqual(first["scouts_sent"], 2)

            observed = False
            placed = None
            for i in range(1, 160):
                cycle(i // 130)
                slots = page.fetch_live_farm_lists(refresh=True)
                rows = [s for s in slots if s.xy == "5|5"]
                if any(s.list_name == OBSERVATION_LIST for s in rows):
                    observed = True
                done = [
                    s for s in rows
                    if s.list_name.startswith("v2-dead-") and s.active
                ]
                if observed and done:
                    placed = done[0]
                    break
            self.assertTrue(observed, "target never entered 觀察效率羊單")
            self.assertIsNotNone(placed, "graduated target was not placed in an open efficiency list")
            entry = obs.entries["5|5"]
            self.assertTrue(entry.classified)
            self.assertTrue((Path(td) / "obs.json").exists())
            lists = {}
            for s in page.fetch_live_farm_lists(refresh=True):
                lists.setdefault(s.list_id, []).append(s)
            for rows in lists.values():
                self.assertFalse(any(r.active for r in rows) and any(not r.active for r in rows))
                names_oasis = [r.is_oasis for r in rows]
                self.assertFalse(any(names_oasis) and not all(names_oasis))


if __name__ == "__main__":
    unittest.main()
