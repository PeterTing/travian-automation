from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import estimate_raw_haul
from travian.modules.dead_farm_scout import (
    SCOUT_INFLIGHT_HOURS,
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUT_RES_QUEUED,
    apply_scout_report,
    parse_scout_report_html,
    plan_next_scouts,
)
from tests.test_dead_farm_scout import DEFENSE_CLEAN_HTML_EN, RESOURCE_CLEAN_HTML


def _metrics(count, avg, last, steady=None):
    return RaidMetrics(
        village_id=1, window_hours=24.0, raid_count=count, total_haul=int(avg * count),
        avg_haul=avg, avg_fill_ratio=None, any_red_or_yellow=False, last_raid_at=1.0,
        last_raid_haul=last, last_raid_capacity=5900, last_raid_fill_ratio=None,
        last_raid_sword="green", steady_haul=steady,
    )


class SteadyHaulTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "t.sqlite3")
        self.server = "https://example.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_wave_stockpile_does_not_inflate_steady_haul(self):
        # (108|90): first raids 513 / 110362 / 112600 drained the stockpile, later raids ~500.
        vid = 10615
        seq = [513, 110362, 112600] + [500, 512, 498, 505, 531]
        for i, h in enumerate(seq):
            self.store.record_raid(self.server, vid, haul_total=h, carry_capacity=5900,
                                   sword_color="green", farm_list_name="auto-dead-1-10",
                                   raided_at=1000.0 + i)
        m = self.store.get_raid_metrics(self.server, vid, window_hours=24.0, now=2000.0)
        self.assertEqual(m.raid_count, len(seq))
        self.assertGreater(m.avg_haul, 20000.0)  # 24h average is inflated by the spike
        self.assertLessEqual(m.steady_haul, 531.0)
        self.assertGreaterEqual(m.steady_haul, 498.0)
        haul, src = estimate_raw_haul({"scouted_resources": 225100}, m, min_history_raids=2)
        self.assertEqual(src, "raid_history_steady")
        self.assertAlmostEqual(haul, m.steady_haul)

    def test_steady_zero_marks_zero(self):
        m = _metrics(3, 100.0, 0, steady=0.0)
        self.assertEqual(estimate_raw_haul({"scouted_resources": 9000}, m, min_history_raids=2), (0.0, "raid_history_zero"))

    def test_single_raid_keeps_shrink_behaviour(self):
        m = _metrics(1, 300.0, 300)
        haul, src = estimate_raw_haul({"scouted_resources": 1000}, m, min_history_raids=2)
        self.assertEqual((haul, src), (300.0, "raid_history_shrink"))


class NoDuplicateResourceScoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "t.sqlite3")
        self.server = "https://example.travian.com"
        self.store.upsert_candidate(self.server, DeadFarmCandidate(
            village_id=101, x=3, y=4, tribe_id=1, village_name="v", player_id=5,
            player_name="p", alliance_id=None, alliance_name=None, population=120,
            inactive_days=3, distance=5.0), now=1000.0)

    def tearDown(self):
        self.tmp.cleanup()

    def _queue_resources(self):
        plan_next_scouts(self.store, self.server, now=1001.0)
        apply_scout_report(self.store, self.server, 101, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=1100.0)
        self.assertEqual(self.store.get_target(self.server, 101)["state"], STATE_SCOUT_RES_QUEUED)

    def test_first_resource_scout_goes_out_then_not_again_while_outstanding(self):
        self._queue_resources()
        first = plan_next_scouts(self.store, self.server, now=1101.0)
        self.assertEqual([a.mode for a in first], [SCOUT_MODE_RESOURCES])
        # simulate successful dispatch marking it in flight
        self.store.update_target(self.server, 101, next_scout_after=1101.0 + SCOUT_INFLIGHT_HOURS * 3600)
        for later in (1101.0 + 1800, 1101.0 + 3600 * 5, 1101.0 + 3600 * 29):
            self.assertEqual(plan_next_scouts(self.store, self.server, now=later), [])
        retry = plan_next_scouts(self.store, self.server, now=1101.0 + SCOUT_INFLIGHT_HOURS * 3600 + 1)
        self.assertEqual([a.mode for a in retry], [SCOUT_MODE_RESOURCES])

    def test_res_queued_without_dispatch_marker_is_scouted_not_held_as_legacy(self):
        # next_scout_after is only written after a real dispatch. NULL means the resource
        # scout was never sent, so it must go out now instead of being assumed in flight
        # for 30h from last_scout_at (live: 33 targets stuck 27-28h with scouts_sent=0/0).
        self._queue_resources()
        self.assertIsNone(self.store.get_target(self.server, 101)["next_scout_after"])
        for later in (1100.0 + 3600, 1100.0 + 4 * 3600, 1100.0 + 28 * 3600):
            acts = plan_next_scouts(self.store, self.server, now=later)
            self.assertEqual([(a.village_id, a.mode) for a in acts], [(101, SCOUT_MODE_RESOURCES)])
        # Once actually dispatched (marker set) it is not duplicated while outstanding.
        self.store.update_target(self.server, 101, next_scout_after=1100.0 + 28 * 3600 + SCOUT_INFLIGHT_HOURS * 3600)
        self.assertEqual(plan_next_scouts(self.store, self.server, now=1100.0 + 29 * 3600), [])
        # An expired send-failure backoff is retried.
        self.store.update_target(self.server, 101, next_scout_after=1100.0 + 30 * 3600)
        retry = plan_next_scouts(self.store, self.server, now=1100.0 + 31 * 3600)
        self.assertEqual([(a.village_id, a.mode) for a in retry], [(101, SCOUT_MODE_RESOURCES)])

    def test_resource_report_finishes_target(self):
        self._queue_resources()
        tr = apply_scout_report(self.store, self.server, 101, parse_scout_report_html(RESOURCE_CLEAN_HTML), now=1200.0)
        self.assertEqual(tr.new_state, "scouted_ready")
        self.assertEqual(plan_next_scouts(self.store, self.server, now=1300.0), [])

    def test_apply_scout_report_preserves_active_probe_slot_metadata(self):
        self._queue_resources()
        self.store.update_target(self.server, 101, state="scouted_ready", farm_list_name="auto-dead-probe", slot_active=1)
        tr = apply_scout_report(self.store, self.server, 101, parse_scout_report_html(RESOURCE_CLEAN_HTML), now=1200.0)
        self.assertEqual(tr.farm_list_name, "auto-dead-probe")
        self.assertTrue(tr.slot_active)
        row = self.store.get_target(self.server, 101)
        self.assertEqual(row["farm_list_name"], "auto-dead-probe")
        self.assertEqual(row["slot_active"], 1)

    def test_scout_def_queued_retries_when_never_sent_or_expired_and_excludes_asi(self):
        # First call transitions candidate -> scout_def_queued without setting next_scout_after
        first = plan_next_scouts(self.store, self.server, now=1001.0)
        self.assertEqual([(a.village_id, a.mode) for a in first], [(101, "defense")])
        # Simulate send failure (next_scout_after stays None) -> next cycle MUST re-dispatch
        retry_unsent = plan_next_scouts(self.store, self.server, now=1100.0)
        self.assertEqual([(a.village_id, a.mode) for a in retry_unsent], [(101, "defense")])
        # Simulate successful dispatch setting 30h in-flight deadline -> no duplicate while in flight
        self.store.update_target(self.server, 101, next_scout_after=1100.0 + SCOUT_INFLIGHT_HOURS * 3600)
        self.assertEqual(plan_next_scouts(self.store, self.server, now=1100.0 + 3600), [])
        # After 30h with no report -> one retry is allowed
        retry_expired = plan_next_scouts(self.store, self.server, now=1100.0 + SCOUT_INFLIGHT_HOURS * 3600 + 1)
        self.assertEqual([(a.village_id, a.mode) for a in retry_expired], [(101, "defense")])
        # Own-alliance ASI target in scout_def_queued must NEVER be dispatched
        self.store.upsert_candidate(self.server, DeadFarmCandidate(
            village_id=202, x=9, y=9, tribe_id=1, village_name="ally", player_id=6,
            player_name="allyp", alliance_id=19, alliance_name="ASI", population=120,
            inactive_days=3, distance=5.0), now=1000.0)
        self.store.update_target(self.server, 202, state="scout_def_queued", next_scout_after=None)
        acts = plan_next_scouts(self.store, self.server, now=1200.0, excluded_alliances=["19", "ASI"])
        self.assertNotIn(202, [a.village_id for a in acts])


if __name__ == "__main__":
    unittest.main()
