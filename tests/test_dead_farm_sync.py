import tests  # noqa: F401  # in-memory store
import tempfile
import unittest
from pathlib import Path

from travian.automations.dead_farm import run_dead_farm_cycle
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_planner import DeadFarmOption, VillageSupply
from travian.modules.dead_farm_scout import (
    STATE_ACTIVE,
    STATE_CANDIDATE,
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUTED_READY,
)
from travian.modules.dead_farm_sync import (
    assign_efficiency_bucket,
    bucket_list_name,
    build_tiered_sync_plan,
)
from travian.modules.runtime_config import default_params_block


def _opt(vid: int, x: int, y: int, eff: float, troops: int = 5, unit: str = "t4") -> DeadFarmOption:
    return DeadFarmOption(
        target_village_id=vid,
        target_x=x,
        target_y=y,
        source_village_id=17314,
        source_village_name="08",
        tribe=7,
        unit=unit,
        category="cavalry",
        n_min=2,
        wave_troops=troops,
        waves_in_flight=1,
        committed_troops=troops,
        distance=5.0,
        round_trip_hr=0.6,
        tied_up_crop=6.0,
        expected_haul=6.0 * eff,
        haul_source="raid_history_24h",
        efficiency_ratio=eff,
        net_resources_per_hr=6.0 * (eff - 1.0),
        marginal_yield_per_troop_hr=10.0,
        off_loss_rate=0.01,
    )


class TestDeadFarmSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead.sqlite3"
        self.store = DeadFarmStore(self.db_path)
        self.server = "https://ts6.x1.international.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def _add_target(self, vid: int, x: int, y: int, state: str):
        cand = DeadFarmCandidate(vid, x, y, 1, f"V{vid}", vid, f"P{vid}", None, None, 100, 3, 5.0)
        self.store.upsert_candidate(self.server, cand)
        self.store.update_target(self.server, vid, state=state, scouted_resources=1000)

    def test_efficiency_buckets_mapping(self):
        self.assertEqual(bucket_list_name(1.0, 10.0), "auto-dead-1-10")
        self.assertEqual(bucket_list_name(20.0, None), "auto-dead-20+")
        self.assertEqual(assign_efficiency_bucket(5.5, "1-10,10-20,20+"), "auto-dead-1-10")
        self.assertEqual(assign_efficiency_bucket(15.0, "1-10,10-20,20+"), "auto-dead-10-20")
        self.assertEqual(assign_efficiency_bucket(25.0, "1-10,10-20,20+"), "auto-dead-20+")
        self.assertIsNone(assign_efficiency_bucket(0.8, "1-10,10-20,20+"))

    def test_probe_graduation_tier_move_and_failed_routing(self):
        self._add_target(101, 1, 1, STATE_SCOUTED_READY)          # probe
        self._add_target(102, 2, 2, STATE_ACTIVE)                 # graduate from probe -> 10-20
        self._add_target(103, 3, 3, STATE_ACTIVE)                 # move 1-10 -> 20+
        self._add_target(104, 4, 4, STATE_SCOUT_FAILED_INACTIVE)  # failed -> auto-dead-failed inactive
        self._add_target(105, 5, 5, STATE_ACTIVE)                 # unprofitable -> auto-dead-failed inactive

        plan = build_tiered_sync_plan(
            self.store,
            self.server,
            probe_allocations=[_opt(101, 1, 1, eff=8.0, troops=3)],
            allocations=[
                _opt(102, 2, 2, eff=14.0, troops=5),
                _opt(103, 3, 3, eff=25.0, troops=6),
            ],
            unprofitable_village_ids=[105],
            existing_list_names={"auto-dead-probe", "auto-dead-1-10"},
            existing_slots_by_vid={
                102: {"list_name": "auto-dead-probe", "active": True, "unit": "t4", "troops": 3},
                103: {"list_name": "auto-dead-1-10", "active": True, "unit": "t4", "troops": 5},
                105: {"list_name": "auto-dead-probe", "active": True, "unit": "t4", "troops": 3},
            },
        )

        self.assertEqual(plan.lists_to_create, ["auto-dead-10-20", "auto-dead-20+", "auto-dead-failed"])
        by_vid = {a.village_id: a for a in plan.actions}
        self.assertEqual(by_vid[101].action, "move")
        self.assertEqual(by_vid[101].from_list, "auto-dead-pending")
        self.assertEqual(by_vid[101].to_list, "auto-dead-probe")
        self.assertTrue(by_vid[101].active)

        self.assertEqual(by_vid[102].action, "move")
        self.assertEqual(by_vid[102].from_list, "auto-dead-probe")
        self.assertEqual(by_vid[102].to_list, "auto-dead-10-20")
        self.assertTrue(by_vid[102].active)

        self.assertEqual(by_vid[103].action, "move")
        self.assertEqual(by_vid[103].to_list, "auto-dead-20+")

        self.assertEqual(by_vid[104].to_list, "auto-dead-failed")
        self.assertFalse(by_vid[104].active)

        self.assertEqual(by_vid[105].action, "move")
        self.assertEqual(by_vid[105].to_list, "auto-dead-failed")
        self.assertFalse(by_vid[105].active)

    def test_automation_cycle_guards_and_dry_run(self):
        cfg = {"params": default_params_block(), "automations": {}, "clocks": {}}
        # Guard 1: disabled by default
        res_off = run_dead_farm_cycle(None, cfg, store=self.store, server=self.server, sync_map_sql=False)
        self.assertTrue(res_off["skipped"])

        # Guard 2: enabled with dry_run=True dispatches zero real browser actions
        cfg["params"]["dead_farm"]["enabled"] = True
        cfg["params"]["dead_farm"]["dry_run"] = True
        cfg["params"]["dead_farm"]["raid_villages"] = "08:12"
        self._add_target(201, 3, 0, STATE_CANDIDATE)

        v08 = VillageSupply(village_id=17314, name="08", x=0, y=0, tribe=7, available_troops={"t4": 50})
        v12 = VillageSupply(village_id=20012, name="12", x=5, y=0, tribe=7, available_troops={"t3": 20})

        res_dry = run_dead_farm_cycle(
            None,
            cfg,
            villages=[v08, v12],
            store=self.store,
            server=self.server,
            sync_map_sql=False,
        )
        self.assertFalse(res_dry["skipped"])
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(len(res_dry["scout_dispatches"]), 1)
        self.assertEqual(res_dry["scout_dispatches"][0]["source_village_id"], 20012)
        self.assertFalse(res_dry["scout_dispatches"][0]["sent"])


if __name__ == "__main__":
    unittest.main()


class DuplicateDeactivationTests(unittest.TestCase):
    def test_deactivate_coords_deactivates_cross_village_duplicate(self):
        import tempfile
        from pathlib import Path
        from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
        from travian.modules.dead_farm_sync import build_tiered_sync_plan

        with tempfile.TemporaryDirectory() as td:
            db = DeadFarmStore(Path(td) / "df.sqlite3")
            srv = "https://example.test"
            db.upsert_candidate(srv, DeadFarmCandidate(village_id=6222, x=-69, y=62, tribe_id=1, village_name="v", player_id=99, player_name="p", alliance_id=0, alliance_name="", population=50, inactive_days=3, distance=10.0))
            db.update_target(srv, 6222, state="scouted_ready")
            plan = build_tiered_sync_plan(
                db,
                srv,
                existing_list_names={"auto-dead-probe"},
                existing_slots_by_vid={6222: {"list_name": "auto-dead-probe", "active": True, "unit": "t1", "troops": 41}},
                target_village_ids={6222},
                deactivate_coords={(-69, 62)},
                trust_live_slots=True,
            )
            self.assertEqual(len(plan.actions), 1)
            self.assertEqual(plan.actions[0].action, "deactivate")
            self.assertFalse(plan.actions[0].active)
            self.assertEqual(plan.actions[0].reason, "moved_or_duplicate_on_other_village")
