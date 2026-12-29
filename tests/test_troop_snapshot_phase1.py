"""Unit tests for Phase 1: unified troop snapshot, oasis budget & distance ordering, and optimizer cap."""

from __future__ import annotations

import unittest

from travian.modules.farm_list_ui import is_oasis_ordered_first
from travian.modules.farm_rules import plan_village
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.troop_snapshot import (
    TroopSnapshot,
    parse_statistics_troops_html,
    parse_viewdata_home_troops,
)


SAMPLE_STATS_HTML = """
<table id="troops" class="troops">
  <tr>
    <th></th>
    <th><img class="unit u61" /></th>
    <th><img class="unit u62" /></th>
    <th><img class="unit u63" /></th>
    <th><img class="unit u64" /></th>
    <th><img class="unit u65" /></th>
    <th><img class="unit u66" /></th>
  </tr>
  <tr>
    <td><a href="/building?newdid=17314&id=16#td">08</a></td>
    <td>27,876</td><td>0</td><td>21</td><td>10831</td><td>3617</td><td>3831</td>
  </tr>
  <tr>
    <td>總和</td><td>27876</td><td>0</td><td>21</td><td>10831</td><td>3617</td><td>3831</td>
  </tr>
</table>
<table id="troops" class="troops">
  <tr>
    <th></th>
    <th><img class="unit u71" /></th>
    <th><img class="unit u72" /></th>
    <th><img class="unit u73" /></th>
    <th><img class="unit u74" /></th>
    <th><img class="unit u75" /></th>
    <th><img class="unit u76" /></th>
  </tr>
  <tr>
    <td><a href="/building?newdid=7739&id=16#td">21-2C</a></td>
    <td>0</td><td>0</td><td>0</td><td>434</td><td>0</td><td>280</td>
  </tr>
</table>
"""


class TroopSnapshotPhase1Tests(unittest.TestCase):
    def test_parse_statistics_troops_html(self):
        totals, tribes = parse_statistics_troops_html(SAMPLE_STATS_HTML)
        self.assertEqual(tribes[17314], 7)  # Egyptians
        self.assertEqual(totals[17314], {"t1": 27876, "t3": 21, "t4": 10831, "t5": 3617, "t6": 3831})
        self.assertEqual(tribes[7739], 8)   # Spartans
        self.assertEqual(totals[7739], {"t4": 434, "t6": 280})
        self.assertEqual(len(totals), 2)

    def test_parse_viewdata_home_troops(self):
        vd = {
            "ownPlayer": {
                "farmLists": [
                    {
                        "id": 483,
                        "ownerVillage": {
                            "id": 17314,
                            "troops": {"ownTroopsAtTown": {"units": {"t1": 53, "t2": 0, "t4": 64}}},
                        },
                    },
                    {
                        "id": 707,
                        "ownerVillage": {
                            "id": 17314,
                            "troops": {"ownTroopsAtTown": {"units": {"t1": 53, "t2": 0, "t4": 64}}},
                        },
                    },
                ]
            }
        }
        homes = parse_viewdata_home_troops(vd)
        self.assertEqual(homes, {17314: {"t1": 53, "t4": 64}})
        snap = TroopSnapshot(total={17314: {"t1": 27876, "t4": 10831}}, home=homes, tribes={17314: 7})
        self.assertEqual(snap.away_for(17314), {"t1": 27823, "t4": 10767})

    def test_inflight_uses_actual_dispatched_troop_counts(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from travian.modules import troop_ledger as ledger
        with tempfile.TemporaryDirectory() as d, patch.object(ledger, "DB_PATH", Path(d) / "l.sqlite3"):
            ledger.record_dispatches([
                {"village_id": 991731, "list_id": 900, "kind": "non", "troops": {"t1": 20, "t4": 5}, "sent_at": 100, "return_at": 300},
                {"village_id": 991731, "list_id": 900, "kind": "non", "troops": {"t1": 10}, "sent_at": 150, "return_at": 400},
                {"village_id": 991731, "list_id": 483, "kind": "oasis", "troops": {"t4": 1}, "sent_at": 100, "return_at": 180},
            ], now=150)
            self.assertEqual(ledger.inflight(160), {991731: {"non": {"t1": 30, "t4": 5}, "oasis": {"t4": 1}}})
            self.assertEqual(ledger.inflight(350), {991731: {"non": {"t1": 10}}})
            self.assertEqual(ledger.inflight(401), {})

    def test_plan_village_uses_total_owned_minus_non_oasis(self):
        # 08-like scenario: home is tiny (t4=5), stats total is large (t4=10831),
        # non-oasis active raids tie up t4=4500 -> oasis_budget t4=6331.
        rows = [
            {"list_id": 483, "slot_id": i, "x": i, "y": 0, "distance": float(i), "order": i, "active": False, "troops": {"t4": 1}}
            for i in range(1, 11)
        ]
        plan = plan_village(
            rows,
            7,
            {"t4": 5},
            total_owned={"t4": 10831},
            non_oasis_reserved={"t4": 4500},
            open_limit=None,
        )
        self.assertEqual(plan["total"], {"t4": 10831})
        self.assertEqual(plan["oasis_budget"], {"t4": 6331})
        self.assertEqual(len(plan["open"]), 10)
        self.assertEqual(len(plan["close"]), 0)

    def test_oasis_ordered_first_by_distance_including_zero_active(self):
        # 08 has oasis-2 (#707, dist 14.4, sort=1) ahead of oasis-1 (#483, dist 1.0, sort=2, 0 active)
        lists = {
            "707": {"id": 707, "name": "oasis-2", "village_id": 17314, "sort_index": 1},
            "483": {"id": 483, "name": "oasis-1", "village_id": 17314, "sort_index": 2},
            "900": {"id": 900, "name": "auto-dead-1-10", "village_id": 17314, "sort_index": 3},
        }
        rows_by_list = {
            "707": [{"active": True, "distance": 14.4, "target_kind": "oasis"}],
            "483": [{"active": False, "distance": 1.0, "target_kind": "oasis"}],
            "900": [{"active": True, "distance": 12.0, "population": 120, "target_name": "DeadV"}],
        }
        ok, moves = is_oasis_ordered_first(lists, rows_by_list)
        self.assertFalse(ok)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0]["oasis_list_id"], "483")
        self.assertEqual(moves[0]["target_list_id"], "707")

        # After dragging #483 above #707 -> idempotent (0 moves)
        lists["483"]["sort_index"] = 1
        lists["707"]["sort_index"] = 2
        ok2, moves2 = is_oasis_ordered_first(lists, rows_by_list)
        self.assertTrue(ok2)
        self.assertEqual(moves2, [])

    def test_cap_to_affordable_uses_owned_total_and_no_cut_restore(self):
        fls = [{"id": 2168, "name": "dead", "village_id": 7739}]
        slots = [
            {"list_id": 2168, "slot_id": "1", "x": 88, "y": -74, "active": True, "pop": 120, "target_name": "V1", "troops": {"t6": 506}},
            {"list_id": 2168, "slot_id": "2", "x": -65, "y": 97, "active": True, "pop": 120, "target_name": "V2", "troops": {"t6": 24}},
        ]
        plan = build_manual_optimization_plan(
            fls,
            slots,
            village_owned_troops={7739: {"t4": 434, "t6": 280}},
            village_tribes={7739: 8},
            village_surplus_budgets={7739: {"t4": 434, "t6": 15}},
        )
        by_coord = {(a.x, a.y): a for a in plan.actions if a.action == "update_troops"}
        # 88|-74 exceeds total owned (506 > 280) -> capped to 280 (NOT momentary home 15!)
        self.assertIn((88, -74), by_coord)
        self.assertEqual(by_coord[(88, -74)].reason, "cap_to_affordable")
        self.assertEqual(by_coord[(88, -74)].to_troops, 280)
        # -65|97 (24 <= 280) must NOT be cut even though home surplus is 15
        self.assertNotIn((-65, 97), by_coord)
        # No restore_home_cap_cut actions exist
        self.assertFalse(any(a.reason == "restore_home_cap_cut" for a in plan.actions))


if __name__ == "__main__":
    unittest.main()
