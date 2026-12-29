import tempfile
from tests.admission_helpers import with_natars_allowed
import unittest
from pathlib import Path

from travian.modules.dead_farm_catapult import (
    CatapultPlan,
    apply_catapult_report,
    defense_intel_block_reason,
    parse_catapult_report_html,
    plan_catapult_demolitions,
    send_catapult_attack,
)
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, MapVillage
from travian.modules.dead_farm_planner import VillageSupply
from travian.modules.runtime_config import SPECS_BY_KEY

SERVER = "https://rog.x1.asia.travian.com"
HOUR = 3600.0


def _village(vid: int = 10004, x: int = 111, y: int = 110, pop: int = 186) -> MapVillage:
    return MapVillage(
        village_id=vid,
        field_id=1000 + vid,
        x=x,
        y=y,
        tribe_id=5,
        village_name=f"Natars {x}|{y}",
        player_id=1,
        player_name="Natars",
        alliance_id=None,
        alliance_name=None,
        population=pop,
        is_capital=False,
    )


class TestCatapultIntelFreshness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)
        self.supply = VillageSupply(
            village_id=16572,
            name="10-Roman-3C",
            x=126,
            y=110,
            tribe=1,
            available_troops={"t5": 200, "t8": 40, "t7": 20},
            smithy_levels={},
            population=900,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_target(self, vid: int, x: int, y: int, *, res_lvl: int = 5) -> dict:
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid,
                x=x,
                y=y,
                tribe_id=5,
                village_name=f"Natars {x}|{y}",
                player_id=1,
                player_name="Natars",
                alliance_id=None,
                alliance_name=None,
                population=186,
                inactive_days=5,
                distance=15.0,
            ),
        )
        self.store.update_target(
            SERVER,
            vid,
            state="scouted_ready",
            has_defenders=0,
            residence_level=res_lvl,
            wall_level=1,
            fail_reason="",
        )
        return self.store.get_target(SERVER, vid)

    def test_runtime_config_default_max_intel_age(self) -> None:
        spec = SPECS_BY_KEY["dead_farm.catapult_max_intel_age_hours"]
        self.assertEqual(spec.default, 24.0)

    def test_latest_defense_scout_times_ignores_resource_only_scouts(self) -> None:
        self._seed_target(10004, 111, 110)
        base = 1798036544.0  # 2026-12-23 22:35 UTC+8
        self.store.record_scout_report(
            SERVER, 10004, report_id="def1", scout_type="defense",
            wall_level=1, residence_level=5, created_at=base,
        )
        self.store.record_scout_report(
            SERVER, 10004, report_id="res1", scout_type="resources",
            wood=100, clay=100, iron=100, crop=100, total_resources=400,
            created_at=base + 30 * HOUR,
        )
        times = self.store.latest_defense_scout_times(SERVER)
        self.assertEqual(times[10004], base)

    def test_population_drops_since_reproduces_111_110_and_clears_after_rescout(self) -> None:
        self._seed_target(10004, 111, 110)
        t_snap_23 = 1797984885.0
        t_def = t_snap_23 + 14.35 * HOUR
        t_snap_24 = t_snap_23 + 24.15 * HOUR
        t_snap_25 = t_snap_23 + 48.55 * HOUR

        self.store.ingest_villages(SERVER, "2026-12-23", [_village(10004, 111, 110, 186)], fetched_at=t_snap_23)
        self.store.ingest_villages(SERVER, "2026-12-24", [_village(10004, 111, 110, 192)], fetched_at=t_snap_24)
        self.store.ingest_villages(SERVER, "2026-12-25", [_village(10004, 111, 110, 177)], fetched_at=t_snap_25)

        drops = self.store.population_drops_since(SERVER, {10004: t_def})
        self.assertEqual(drops[10004], (192, 177, "2026-12-25"))

        drops_after_rescout = self.store.population_drops_since(SERVER, {10004: t_snap_25 + 60.0})
        self.assertNotIn(10004, drops_after_rescout)

    def test_population_drops_since_ignores_growth_and_missing_snapshots(self) -> None:
        self._seed_target(10003, 112, 106)
        self.assertEqual(self.store.population_drops_since(SERVER, {10003: 1000.0}), {})
        self.store.ingest_villages(SERVER, "2026-12-24", [_village(10003, 112, 106, 200)], fetched_at=1000.0)
        self.store.ingest_villages(SERVER, "2026-12-25", [_village(10003, 112, 106, 204)], fetched_at=2000.0)
        self.assertEqual(self.store.population_drops_since(SERVER, {10003: 1200.0}), {})

    def test_plan_catapult_blocks_missing_stale_and_pop_dropped_allows_fresh(self) -> None:
        now = 1798179600.0
        t_stale = dict(self._seed_target(10004, 111, 110), _defense_scout_at=now - 34.2 * HOUR, _pop_drop=None)
        t_missing = dict(self._seed_target(10005, 115, 110), _defense_scout_at=None, _pop_drop=None)
        t_drop = dict(self._seed_target(10006, 116, 110), _defense_scout_at=now - 2.0 * HOUR, _pop_drop=(200, 185, "2026-12-25"))
        t_fresh = dict(self._seed_target(10003, 112, 106), _defense_scout_at=now - 2.3 * HOUR, _pop_drop=None)

        plans = plan_catapult_demolitions(
            [t_stale, t_missing, t_drop, t_fresh],
            [self.supply],
            now=now,
            max_distance=200.0,
            max_per_cycle=5,
            max_intel_age_hours=24.0,
            require_fresh_intel=True,
        )
        self.assertEqual([(p.target_x, p.target_y) for p in plans], [(112, 106)])
        self.assertTrue(str(defense_intel_block_reason(t_stale, now=now, require_fresh_intel=True)).startswith("stale_defense_scout:"))
        self.assertEqual(defense_intel_block_reason(t_missing, now=now, require_fresh_intel=True), "missing_defense_scout")
        self.assertEqual(defense_intel_block_reason(t_drop, now=now, require_fresh_intel=True), "population_drop:200->185")
        self.assertIsNone(defense_intel_block_reason(t_fresh, now=now, require_fresh_intel=True))

    @with_natars_allowed
    def test_send_catapult_attack_blocks_stale_pop_drop_missing_and_allows_fresh(self) -> None:
        now = 1798179600.0
        self._seed_target(10004, 111, 110)
        plan = CatapultPlan(
            source_village_id=16572,
            source_village_name="10-Roman-3C",
            target_village_id=10004,
            target_village_name="Natars 111|110",
            target_x=111,
            target_y=110,
            target_alliance_id=None,
            target_alliance_name=None,
            source_tribe=1,
            building_type="residence",
            building_gid=25,
            building_level=5,
            catapults=8,
            escort_unit="t5",
            escort_count=12,
            distance=15.0,
        )

        # No defense scout (resource-only).
        self.store.record_scout_report(
            SERVER, 10004, report_id="res-only", scout_type="resources",
            wood=10, clay=10, iron=10, crop=10, total_resources=40, created_at=now - HOUR,
        )
        r_miss = send_catapult_attack(None, plan, store=self.store, server=SERVER, dry_run=True, now=now, max_intel_age_hours=24.0)
        self.assertFalse(r_miss["sent"])
        self.assertEqual(r_miss["error"], "stale_defense_intel:missing_defense_scout")

        # Stale defense scout.
        self.store.record_scout_report(
            SERVER, 10004, report_id="def-old", scout_type="defense",
            wall_level=1, residence_level=5, created_at=now - 34.2 * HOUR,
        )
        r_stale = send_catapult_attack(None, plan, store=self.store, server=SERVER, dry_run=True, now=now, max_intel_age_hours=24.0)
        self.assertTrue(str(r_stale["error"]).startswith("stale_defense_intel:stale_defense_scout:"))

        # Fresh defense scout, but population dropped after it.
        self.store.ingest_villages(SERVER, "2026-12-24", [_village(10004, 111, 110, 192)], fetched_at=now - 10 * HOUR)
        self.store.record_scout_report(
            SERVER, 10004, report_id="def-fresh", scout_type="defense",
            wall_level=1, residence_level=5, created_at=now - 5 * HOUR,
        )
        self.store.ingest_villages(SERVER, "2026-12-25", [_village(10004, 111, 110, 177)], fetched_at=now - HOUR)
        r_drop = send_catapult_attack(None, plan, store=self.store, server=SERVER, dry_run=True, now=now, max_intel_age_hours=24.0)
        self.assertEqual(r_drop["error"], "stale_defense_intel:population_drop:192->177")

        # Fresh defense scout after the snapshot clears the block.
        self.store.record_scout_report(
            SERVER, 10004, report_id="def-newest", scout_type="defense",
            wall_level=1, residence_level=5, created_at=now - 0.5 * HOUR,
        )
        r_ok = send_catapult_attack(None, plan, store=self.store, server=SERVER, dry_run=True, now=now, max_intel_age_hours=24.0)
        self.assertTrue(r_ok["ok"])
        self.assertNotIn("error", r_ok)

    def test_parse_and_apply_report_161446145_target_missing_before_arrival(self) -> None:
        self._seed_target(10004, 111, 110, res_lvl=5)
        self.store.record_catapult_mission(
            SERVER,
            target_village_id=10004,
            source_village_id=16572,
            target_x=111,
            target_y=110,
            building_type="residence",
            building_gid=25,
            initial_level=5,
            catapults_sent=8,
            escort_unit="t5",
            escort_count=12,
            status="in_flight",
        )
        html_snippet = (
            "<table><tr><th>資訊</th><td>"
            "<div>行宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。</div>"
            "<div>伐木場等级 2被摧毁</div>"
            "</td></tr></table>"
        )
        outcomes = parse_catapult_report_html(html_snippet)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].building_type, "residence")
        self.assertEqual(outcomes[0].new_level, 0)
        self.assertTrue(outcomes[0].target_missing)
        self.assertEqual(outcomes[0].random_hits, ("伐木場等级 2被摧毁",))

        apply_catapult_report(self.store, SERVER, 10004, outcomes, report_id="161446145", now=1798178239.0)
        self.assertEqual(self.store.get_target(SERVER, 10004)["residence_level"], 0)
        m = self.store.list_catapult_missions(SERVER, limit=1)[0]
        self.assertEqual(m["status"], "completed")
        self.assertEqual(m["note"], "target_missing_before_arrival; random_hit: 伐木場等级 2被摧毁")


if __name__ == "__main__":
    unittest.main()
