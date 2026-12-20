"""Unit tests for Phase 1 fixes: non-scout filter, recent steady_haul downsizing, and open_pending reserve."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_rules as rules
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_NON_SCOUT,
    STATE_SCOUT_DEF_QUEUED,
    apply_scout_report,
    parse_scout_report_html,
)


BATTLE_MULTI_UNIT_HTML = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>軍隊</td><td>500</td><td>0</td><td>0</td><td>200</td><td>100</td><td>0</td><td>0</td><td>50</td></tr>
    <tr class="casualties"><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <div class="info">行宮 等級 10</div>
</div>
"""

BATTLE_SINGLE_NON_SCOUT_HTML = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>803</td></tr>
    <tr class="casualties"><td>Casualties</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
</div>
"""


class Phase1FixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "test.sqlite3")
        self.server = "https://rog.x1.asia.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def test_non_scout_battle_reports_rejected_and_ignored(self):
        rep1 = parse_scout_report_html(BATTLE_MULTI_UNIT_HTML, report_id="r_multi")
        self.assertEqual(rep1.scout_type, SCOUT_MODE_NON_SCOUT)

        rep2 = parse_scout_report_html(BATTLE_SINGLE_NON_SCOUT_HTML, report_id="r_t6")
        self.assertEqual(rep2.scout_type, SCOUT_MODE_NON_SCOUT)

        self.store.upsert_candidates(
            self.server,
            [DeadFarmCandidate(
                village_id=18851, field_id=2, x=-20, y=-7, tribe_id=1, village_name="JLT15",
                player_id=153, player_name="TLJ", alliance_id=6, alliance_name="^^",
                population=599, inactive_days=3, distance=20.0,
            )],
        )
        self.store.update_target(self.server, 18851, state=STATE_SCOUT_DEF_QUEUED)
        tr = apply_scout_report(self.store, self.server, 18851, rep1)
        self.assertEqual(tr.new_state, STATE_SCOUT_DEF_QUEUED)
        self.assertEqual(tr.fail_reason, "non_scout_report_ignored")
        t = self.store.get_target(self.server, 18851)
        self.assertIsNone(t["residence_level"])

    def test_steady_haul_shrinks_immediately_when_target_drained(self):
        self.store.upsert_candidates(
            self.server,
            [DeadFarmCandidate(
                village_id=10330, field_id=3, x=116, y=-46, tribe_id=1, village_name="Drained",
                player_id=1, player_name="P", alliance_id=None, alliance_name=None,
                population=20, inactive_days=5, distance=30.0,
            )],
        )
        self.store.update_target(self.server, 10330, state="scouted_ready")
        # 5 fat stockpile-sweep raids followed by 5 drained raids (20-40 haul)
        hauls = [4000, 3500, 3200, 2800, 2500, 21, 38, 18, 40, 25]
        for idx, h in enumerate(hauls):
            self.store.record_raid(
                self.server,
                village_id=10330,
                farm_list_name="auto-dead-1-10",
                source_village_id=18268,
                haul_total=h,
                carry_capacity=5000,
                sword_color="green",
                raided_at=1000.0 + idx * 600.0,
            )
        m = self.store.raid_metrics(self.server, 10330, window_hours=24.0, now=10000.0)
        # Recent 5 raids median = 25.0 (not inflated by the 2500-3500 stockpile raids)
        self.assertEqual(m.steady_haul, 25.0)

    def test_open_pending_reserves_one_clear_wave_not_all_surplus(self):
        rows = [
            {"list_id": 898, "x": 100 + i, "y": 100, "distance": 10.0, "active": True, "troops": {"t4": 1}}
            for i in range(50)
        ]
        # Large surplus above burst(50*1.1=55) + CLEAR_COUNT(200) = 255
        b_large = rules.dead_farm_surplus_budget(
            {"t4": 500}, rows, tribe=3, total_owned={"t4": 3000}, open_pending=4
        )
        self.assertEqual(b_large["t4"], 500 - math.ceil(50 * rules.CLEAR_DEMAND_BUFFER) - rules.CLEAR_COUNT)
        self.assertGreater(b_large["t4"], 200)

        # Small home <= burst + CLEAR_COUNT -> still 0 (protects oasis & next clear wave)
        b_small = rules.dead_farm_surplus_budget(
            {"t4": 250}, rows, tribe=3, total_owned={"t4": 3000}, open_pending=4
        )
        self.assertEqual(b_small["t4"], 0)


if __name__ == "__main__":
    unittest.main()
