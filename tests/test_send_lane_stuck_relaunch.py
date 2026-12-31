import unittest
from unittest.mock import patch

from travian.modules import farm_list as fl
from travian.modules import farm_list_ui as ui
from travian.modules import farm_send as fs
from travian.modules import patrol
from tests.test_farm_round import NOW
from tests import test_phase2_single_owner_and_direct_reopen as _phase2


class _Loc:
    def count(self):
        return 1


class _Page:
    def on(self, *a, **kw):
        return None

    def locator(self, sel):
        return _Loc()

    def wait_for_timeout(self, ms):
        return None


class SendLaneStuckTests(_phase2.TestPhase2SingleOwnerSendLane):
    def _run(self, results):
        lists = [{"id": 2011, "name": "11 mins timer", "village_id": 17314, "village": "08", "sort_index": 1}]
        rows = [{
            "list_id": 2011, "slot_id": "201", "x": 160, "y": 125, "distance": 2.2,
            "active": True, "is_oasis": False, "target_name": "Target", "icon": "1",
            "raid_at": str(int(NOW - 600)), "troops": {"t4": 5},
        }]
        clock = [NOW]
        lane = fs.SendLane(clock=lambda: clock[0])
        it = iter(results)
        raised = []
        with (
            patch.object(fl, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(fl, "list_farm_lists", lambda page: list(lists)),
            patch.object(fl, "fill_missing_rows", lambda page, ls, sl: sl),
            patch.object(patrol, "red_sword_slots", lambda page: [dict(r) for r in rows]),
            patch.object(ui, "click_start_all_farm_lists_ui", lambda page: next(it)),
        ):
            for _ in results:
                clock[0] += 900
                try:
                    fs.send_round(_Page(), lane, notify=lambda m: None, clock=lambda: clock[0])
                    raised.append(False)
                except fs.SendLaneStuck:
                    raised.append(True)
        return raised

    def test_three_presses_without_send_response_relaunch_the_send_browser(self):
        fail = {"ok": False, "reason": "no_send_responses", "per_list": {}, "total_raids": 0}
        self.assertEqual(self._run([fail, fail, fail]), [False, False, True])

    def test_a_good_press_resets_the_count(self):
        fail = {"ok": False, "reason": "no_send_responses", "per_list": {}, "total_raids": 0}
        good = {"ok": True, "lists_sent": 1, "total_raids": 1, "elapsed_s": 0.1,
                "per_list": {"2011": {"arrivals": {"201": int(NOW + 300)}, "error_samples": []}}}
        self.assertEqual(self._run([fail, fail, good, fail, fail]), [False] * 5)

    def test_start_all_presses_as_is_with_clear_grace_rows_staying_open(self):
        pass

    def test_send_lane_has_no_row_toggle_helpers(self):
        pass

    def test_normalize_and_save_rules_always_persist_planner_keys(self):
        pass


if __name__ == "__main__":
    unittest.main()
