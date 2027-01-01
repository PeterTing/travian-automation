"""Real-path lifecycle tests: Sender, QuarantineHandler, DiscoveryScouter, Demolisher, ObservationTracker."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.fake_game_page import FakeGamePage
from travian.v2.demolisher import Demolisher
from travian.v2.models import PlannedRow, TargetRecord, VillageState
from travian.v2.observation import ObservationTracker
from travian.v2.quarantine import QuarantineHandler
from travian.v2.scouter import DiscoveryScouter, ScoutReport
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway


class TestV2RolesAndLifecycle(unittest.TestCase):
    def setUp(self):
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)
        self.v_scout = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t4": 500, "t5": 5000, "t7": 98, "t8": 228}, home_troops={"t4": 500, "t5": 5000})

    def test_regression_1203_sender_dedicated_lane_never_blocked_by_other_jobs(self):
        # 12:03 Patrol #1: 11:45:07 -> 12:01:10 (16 min gap) must be impossible.
        # Sender runs on its own thread with short simulated interval while a slow organizer sleeps.
        sender = Sender(self.gw, interval_seconds=0.05)
        sender.start_dedicated_lane(poll_sleep=0.01)
        try:
            # Simulate a heavy blocking ListOrganizer job on main thread (0.22s = >4 cycles)
            time.sleep(0.22)
        finally:
            sender.stop_dedicated_lane()
        self.assertGreaterEqual(len(sender.history), 3, "Sender must keep pressing Start all while other jobs run")
        self.assertLess(sender.max_gap_seconds, 0.15, "Sender gap must stay bounded")
        self.assertEqual(self.page.start_all_presses, len(sender.history))

    def test_sender_has_no_standby_active_gate(self):
        # Even if a holding list accidentally has an active row, Sender STILL presses Start all!
        self.page.seed_slot("死羊復活", "82|-67", {"t5": 2}, active=True)
        sender = Sender(self.gw)
        ev = sender.press_once()
        self.assertTrue(ev.ok)
        self.assertEqual(self.page.start_all_presses, 1)

    def test_regression_1203_scouter_prevents_hourly_duplicate_defense_scouts(self):
        # 12:03 Patrol #2: 160|-73 scouted at 08:33, 09:50, 10:57, 12:00 despite 24h cooldown!
        with tempfile.TemporaryDirectory() as td:
            store_path = Path(td) / "scouts.json"
            scouter = DiscoveryScouter(self.gw, store_path=store_path, rescout_cooldown_hours=24.0)
            tgt = TargetRecord("160|-73", 160, -73, player_id=500, is_natars=False)
            t0 = 1_700_000_000.0

            # 08:33 dispatch -> sends 1 resource + 1 defense
            d1 = scouter.dispatch_two_waves(scout_village=self.v_scout, targets=[tgt], now=t0)
            self.assertEqual(len(d1), 2)

            # Simulate v1 bug: someone requeues candidate at 09:50, 10:57, 12:00 AND even restarts process!
            for offset_min in (77, 144, 207):
                scouter2 = DiscoveryScouter(self.gw, store_path=store_path, rescout_cooldown_hours=24.0)
                scouter2.enqueue_candidate("160|-73")  # Must NOT wipe in_flight or last_def_scout_at!
                d_dup = scouter2.dispatch_two_waves(scout_village=self.v_scout, targets=[tgt], now=t0 + offset_min * 60)
                self.assertEqual(d_dup, [], f"Duplicate scout fired at +{offset_min}m!")

            # Report arrives at +2h -> clears in_flight, but 24h cooldown STILL blocks rescout at +5h
            scouter3 = DiscoveryScouter(self.gw, store_path=store_path, rescout_cooldown_hours=24.0)
            self.page.seed_slot("待偵測", "160|-73", {"t5": 2}, active=False)
            scouter3.apply_report(
                report=ScoutReport("160|-73", "defense", has_defenders=False, wall=0, residence=0),
                target=tgt, village=self.v_scout, src_list="待偵測", now=t0 + 7200,
            )
            self.assertEqual(
                scouter3.dispatch_two_waves(scout_village=self.v_scout, targets=[tgt], now=t0 + 5 * 3600),
                [],
            )

            # After 24h + 1s from last_def_scout_at -> allowed again
            ok_after, _ = scouter3.can_dispatch("160|-73", "defense", t0 + 7200 + 86401)
            self.assertTrue(ok_after)

    def test_scouter_4_defended_buckets_with_t9_22_and_4day_recheck_only_if_inactive(self):
        scouter = DiscoveryScouter(self.gw, recheck_days=4.0)
        t0 = 1_700_000_000.0
        cases = [
            ("1|1", 0, 0, 0, "城內有兵力、無城牆無行宮"),
            ("1|2", 5, 0, 0, "城內有兵力、有城牆無行宮"),
            ("1|3", 0, 3, 0, "城內有兵力、無城牆有行宮"),
            ("1|4", 4, 2, 0, "城內有兵力、有城牆有行宮"),
        ]
        for xy, w, r, p, expected_bucket in cases:
            self.page.seed_slot("待偵測", xy, {"t5": 2}, active=False)
            tgt = TargetRecord(xy, int(xy.split("|")[0]), int(xy.split("|")[1]), player_id=100)
            b = scouter.apply_report(
                report=ScoutReport(xy, "defense", has_defenders=True, wall=w, residence=r, palace=p),
                target=tgt, village=self.v_scout, src_list="待偵測", now=t0,
            )
            self.assertEqual(b, expected_bucket)
            sl = self.page.read_slot_by_xy(expected_bucket, xy)
            self.assertIsNotNone(sl)
            self.assertFalse(sl["active"])
            self.assertEqual(sl["troops"], {"t9": 22})

        # Day 3 (< 4 days): nothing requeued even if inactive
        self.assertEqual(scouter.evaluate_4day_rechecks(inactive_xys_from_map={"1|1", "1|2"}, now=t0 + 3 * 86400), [])
        # Day 4.1: ONLY targets that are inactive again on map.sql return to 待偵測!
        requeued = scouter.evaluate_4day_rechecks(inactive_xys_from_map={"1|1", "1|3"}, now=t0 + 4.1 * 86400)
        self.assertEqual(set(requeued), {"1|1", "1|3"})
        self.assertEqual(scouter.records["1|1"].bucket, "待偵測")
        self.assertEqual(scouter.records["1|2"].bucket, "城內有兵力、有城牆無行宮")

    def test_full_end_to_end_lifecycle_discovery_demolish_24h_observation_quarantine(self):
        t0 = 1_700_000_000.0
        scouter = DiscoveryScouter(self.gw)
        demolisher = Demolisher(self.gw)
        obs = ObservationTracker()
        qh = QuarantineHandler(self.gw)

        # 1. Discovery -> scout finds 0 defenders + wall=3 + res=2 -> 待拆除
        tgt = TargetRecord("50|50", 50, 50, player_id=777, is_natars=False, has_def=0, wall=3, res=2, lootable=5000)
        self.page.seed_slot("待偵測", "50|50", {"t5": 2}, active=False)
        b = scouter.apply_report(
            report=ScoutReport("50|50", "defense", has_defenders=False, wall=3, residence=2),
            target=tgt, village=self.v_scout, src_list="待偵測", now=t0,
        )
        self.assertEqual(b, "待拆除")

        # 2. Demolisher sends rams + catas
        dp = demolisher.plan_and_dispatch(source_village=self.v_scout, target=tgt)
        self.assertEqual(dp.action, "send_demolish")
        self.assertGreater(dp.rams, 0)
        self.assertGreater(dp.catas, 0)

        # 3. After demolition (wall=0, res=0) -> ready_for_observation -> 6h/6 non-full or 24h observation
        tgt_clean = TargetRecord("50|50", 50, 50, player_id=777, is_natars=False, has_def=0, wall=0, res=0, lootable=5000)
        self.assertEqual(demolisher.plan_and_dispatch(source_village=self.v_scout, target=tgt_clean).action, "ready_for_observation")
        # Oases rejected from observation (Decision #1)
        with self.assertRaises(ValueError):
            obs.admit_dead_farm(xy="51|51", village_id=16572, now=t0, is_oasis=True)
        obs.admit_dead_farm(xy="50|50", village_id=16572, now=t0, is_oasis=False, initial_troops=2)
        # Dynamic troop upsize on full bag
        nxt = obs.record_raid(xy="50|50", haul=200, carry_cap=200, troop_count=2)
        self.assertGreater(nxt, 2)
        self.assertFalse(obs.is_ready_to_classify("50|50", t0 + 23.9 * 3600))
        self.assertTrue(obs.is_ready_to_classify("50|50", t0 + 24.0 * 3600))
        for _ in range(6):
            obs.record_raid(xy="50|50", haul=100, carry_cap=300, troop_count=2)
        self.assertFalse(obs.is_ready_to_classify("50|50", t0 + 5.9 * 3600))
        self.assertEqual([e.xy for e in obs.pop_ready_targets(t0 + 6.0 * 3600)], ["50|50"])

        # 4. Real player gets yellow sword -> QuarantineHandler moves BOTH 50|50 AND player 777's other village 60|60 to 死羊復活!
        self.page.seed_slot("v2-yellow-sword", "50|50", {"t5": 4}, active=False)
        self.page.seed_slot("v2-dead-e20-50", "60|60", {"t5": 4}, active=True)
        row = PlannedRow(16572, "50|50", 50, 50, 50, 50, 70.0, False, None, False, 777, {"t5": 4}, {"t5": 4}, 5.0, 28, 100, 100, 5.0, False, icon=2)
        dec = qh.process_quarantine_row(
            row=row,
            src_list="v2-yellow-sword",
            targets={"50|50": tgt_clean, "60|60": TargetRecord("60|60", 60, 60, player_id=777, is_natars=False)},
            all_active_slots_by_player={777: [("v2-dead-e20-50", "60|60")]},
        )
        self.assertEqual(dec.disposition, "player_revived")
        self.assertEqual(dec.moved_extra_xys, ["60|60"])
        self.assertFalse(self.page.read_slot_by_xy("死羊復活", "50|50")["active"])
        self.assertFalse(self.page.read_slot_by_xy("死羊復活", "60|60")["active"])

    def test_demolisher_skips_natars_capital_palace_and_koala(self):
        dem = Demolisher(self.gw)
        cap = TargetRecord("9|9", 9, 9, is_natars=True, has_def=0, wall=0, res=0, pal=10)
        self.assertEqual(dem.plan_and_dispatch(source_village=self.v_scout, target=cap, is_capital_palace=True).action, "skip_capital_palace")
        koala = TargetRecord("8|8", 8, 8, alliance_name="KOALA", has_def=0, wall=5, res=5)
        self.assertEqual(dem.plan_and_dispatch(source_village=self.v_scout, target=koala).action, "skip_koala")

    def test_same_cycle_owner_cleanup_of_unexpected_active_holding_row(self):
        # Peter 12:07 + 12:03 Patrol #4 (#2265 82|-67 briefly active)
        self.page.seed_slot("死羊復活", "82|-67", {"t5": 2}, active=True)
        qh = QuarantineHandler(self.gw)
        res = qh.cleanup_unexpected_active_rows({"死羊復活": [{"xy": "82|-67", "active": True}]})
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0].ok)
        self.assertFalse(self.page.read_slot_by_xy("死羊復活", "82|-67")["active"])


    def test_scouter_died_and_cranny_gt_warehouse_transitions(self):
        scouter = DiscoveryScouter(self.gw)
        t0 = 1_700_000_000.0
        self.page.seed_slot("待偵測", "70|70", {"t5": 2}, active=False)
        b_died = scouter.apply_report(
            report=ScoutReport("70|70", "defense", scout_died=True),
            target=TargetRecord("70|70", 70, 70), village=self.v_scout, src_list="待偵測", now=t0,
        )
        self.assertEqual(b_died, "偵查失敗")
        self.assertFalse(self.page.read_slot_by_xy("偵查失敗", "70|70")["active"])

        b_cranny = scouter.apply_report(
            report=ScoutReport("71|71", "resources", max_res=200, cranny=500),
            target=TargetRecord("71|71", 71, 71), village=self.v_scout, src_list="待偵測", now=t0,
        )
        self.assertEqual(b_cranny, "山洞大於倉庫")

    def test_quarantine_oasis_and_natars_dispositions(self):
        qh = QuarantineHandler(self.gw)
        oasis_row = PlannedRow(17314, "-112|108", -112, 108, -10, 10, 14.0, True, "brick_iron", False, None, {"t4": 2}, {"t4": 2}, 1.5, 9, 25, 25, 8.0, False, icon=3)
        self.assertEqual(qh.process_quarantine_row(row=oasis_row, src_list="v2-red-sword", targets={}).disposition, "oasis_requeue_clear")
        natars_row = PlannedRow(17314, "-34|140", -34, 140, -10, 10, 14.0, False, None, True, 1, {"t4": 2}, {"t4": 2}, 1.5, 9, 25, 25, 8.0, False, icon=3)
        self.assertEqual(qh.process_quarantine_row(row=natars_row, src_list="v2-red-sword", targets={}).disposition, "natars_rescout_demolish")


if __name__ == "__main__":
    unittest.main()
