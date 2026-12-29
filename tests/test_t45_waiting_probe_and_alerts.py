"""Regression tests: standby/waiting lists are never sent and stay inactive, unproven probes are
sized from the passive-defence floor only, no-pause sword alerts use accurate wording, troop
corrections run before moves/adds, and the troop-edit UI verifies the saved count."""

import ast
import inspect
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from tests import MEMORY
from travian.automations import dead_farm as df
from travian.modules import farm_list as farm
from travian.modules import farm_send as lane_module
from travian.modules import patrol
from travian.modules.dead_farm_player_pause import format_player_pause_alert
from travian.modules.farm_send import SendLane, is_standby_farm_list

NOW = 1_797_500_000.0


def slot(list_id, x, active=True, **extra):
    base = {"list_id": list_id, "x": x, "y": 0, "slot_id": f"s{list_id}-{x}", "active": active,
            "troops": {"t1": 2}, "distance": 3.0, "village_id": 18256}
    base.update(extra)
    return base


class FixedRng:
    def uniform(self, low, high):
        return low

    def randint(self, low, high):
        return low


class StandbyNames(unittest.TestCase):
    def test_standby_names(self):
        for name in ("auto-dead-waiting", "Auto-Dead-Waiting ", "auto-dead-pending", "auto-dead-failed",
                     "auto-dead-standby", "auto-dead-parked"):
            self.assertTrue(is_standby_farm_list(name), name)

    def test_non_standby_names(self):
        for name in ("auto-dead-probe", "auto-dead-1-10", "wait-scout", "wait scout", "dead", "oasis-1", ""):
            self.assertFalse(is_standby_farm_list(name), name)


class SendRoundSkipsStandby(unittest.TestCase):
    def setUp(self):
        self.lists = [
            {"id": 2257, "name": "auto-dead-waiting"},
            {"id": 2247, "name": "auto-dead-waiting"},
            {"id": 2230, "name": "auto-dead-pending"},
            {"id": 2232, "name": "auto-dead-failed"},
            {"id": 2235, "name": "auto-dead-probe"},
        ]
        # (181|-76) style row: active on the waiting list must never be raided.
        self.rows = [slot(2257, 181), slot(2247, 5), slot(2230, 6), slot(2232, 7), slot(2235, 8)]
        self.calls = []
        patches = [
            (farm, "open_farm_lists", lambda page, fresh=False: None),
            (farm, "list_farm_lists", lambda page: [dict(x) for x in self.lists]),
            (patrol, "red_sword_slots", lambda page: [dict(r) for r in self.rows]),
            (farm, "fill_missing_rows", lambda page, lists, slots: slots),
            (lane_module, "send_rows", self.fake_send),
        ]
        self.saved = [(t, n, getattr(t, n)) for t, n, _ in patches]
        for t, n, v in patches:
            setattr(t, n, v)
        MEMORY["automations"]["farm_list"] = {"enabled": True, "rules": {}, "send_notes": {}, "last_sent": {}}

    def tearDown(self):
        for t, n, v in self.saved:
            setattr(t, n, v)

    def fake_send(self, page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
        self.calls.append((str(list_id), sorted(slot_ids)))
        return {"ok": True, "raids_sent": len(slot_ids), "arrivals": []}

    def page(self):
        class Page:
            def wait_for_timeout(self, ms):
                return None
        return Page()

    def test_waiting_pending_failed_lists_are_never_sent(self):
        # Any active standby row blocks the global Start all.
        wake = lane_module.send_round(self.page(), SendLane(clock=lambda: NOW), notify=lambda t: None,
                                      clock=lambda: NOW, rng=FixedRng())
        self.assertEqual(self.calls, [])
        self.assertEqual(wake, NOW + 60)
        for row in self.rows:
            if row["list_id"] != 2235:
                row["active"] = False
        MEMORY["clocks"].pop("start_all", None)
        lane_module.send_round(self.page(), SendLane(clock=lambda: NOW), notify=lambda t: None,
                               clock=lambda: NOW, rng=FixedRng())
        sent_lists = {c[0] for c in self.calls}
        self.assertNotIn("2257", sent_lists)
        self.assertNotIn("2247", sent_lists)
        self.assertNotIn("2230", sent_lists)
        self.assertNotIn("2232", sent_lists)
        self.assertIn("2235", sent_lists)


class StandbyRowsForcedInactive(unittest.TestCase):
    def test_active_rows_on_standby_lists_are_deactivated(self):
        lists = [
            {"id": 2257, "name": "auto-dead-waiting"},
            {"id": 2247, "name": "auto-dead-waiting"},
            {"id": 2230, "name": "auto-dead-pending"},
            {"id": 2235, "name": "auto-dead-probe"},
        ]
        slots = [
            {"list_id": 2257, "slot_id": 112609, "active": True, "x": 181, "y": -76},
            {"list_id": 2247, "list_name": "auto-dead-waiting", "slot_id": 2, "active": True, "x": 1, "y": 1},
            {"list_id": 2230, "slot_id": 3, "active": False, "x": 2, "y": 2},
            {"list_id": 2235, "slot_id": 4, "active": True, "x": 3, "y": 3},
        ]
        calls = []
        with mock.patch.object(farm, "open_farm_lists", lambda page, fresh=False: None), \
                mock.patch.object(farm, "deactivate_slot", lambda page, lid, sid: calls.append((lid, sid)) or True):
            res = df.enforce_standby_lists_inactive(object(), slots, lists)
        self.assertEqual(res["checked"], 2)
        self.assertEqual(res["deactivated"], 2)
        self.assertEqual(sorted(calls), [(2247, 2), (2257, 112609)])
        self.assertEqual(res["errors"], [])

    def test_no_active_standby_rows_is_noop(self):
        lists = [{"id": 2257, "name": "auto-dead-waiting"}]
        slots = [{"list_id": 2257, "slot_id": 1, "active": False, "x": 95, "y": -76}]
        with mock.patch.object(farm, "deactivate_slot", side_effect=AssertionError("must not deactivate")):
            res = df.enforce_standby_lists_inactive(object(), slots, lists)
        self.assertEqual((res["checked"], res["deactivated"]), (0, 0))


class UnprovenProbeSizing(unittest.TestCase):
    def test_large_scouted_wave_is_shrunk_to_small_probe(self):
        # live -108|-32: planner wanted 50 from scout lootable 20,844; wall 0 -> floor 1.
        self.assertEqual(df.unproven_probe_wave_size(1, 50), 5)
        self.assertEqual(df.unproven_probe_wave_size(1, 25), 5)

    def test_small_current_wave_is_not_raised_above_itself_below_margin(self):
        self.assertEqual(df.unproven_probe_wave_size(1, 3), 3)

    def test_zero_current_uses_small_default(self):
        self.assertEqual(df.unproven_probe_wave_size(1, 0), 5)

    def test_passive_defence_floor_wins(self):
        # wall 4 Hun t1 floor 46 stays 46 (live -148|-77)
        self.assertEqual(df.unproven_probe_wave_size(46, 50), 46)
        self.assertEqual(df.unproven_probe_wave_size(13, 5), 13)

    def test_sizing_takes_no_resource_input(self):
        params = list(inspect.signature(df.unproven_probe_wave_size).parameters)
        self.assertEqual(params, ["n_min", "wave_troops"])


class NoPauseAlertTitle(unittest.TestCase):
    def test_sword_loss_without_defender_evidence_does_not_claim_defenders(self):
        text = format_player_pause_alert(171, "MOJJ", [{"trigger_x": 92, "trigger_y": -76, "reason": "sword_loss"}], [])
        self.assertTrue(text.startswith("⚠️ 目標出現紅黃劍／掉兵（已鎖定，無啟用羊單列）"))
        self.assertNotIn("偵測到防兵", text)

    def test_defender_evidence_keeps_defender_title(self):
        text = format_player_pause_alert(171, "MOJJ", [{"trigger_x": 92, "trigger_y": -76, "reason": "scout_defenders"}], [])
        self.assertTrue(text.startswith("⚠️ 目標偵測到防兵（已鎖定，無啟用羊單列）"))

    def test_paused_rows_keep_pause_title(self):
        rows = [{"list_name": "dead", "owner_village_id": 1, "x": 1, "y": 2}]
        text = format_player_pause_alert(171, "MOJJ", [{"trigger_x": 92, "trigger_y": -76, "reason": "sword_loss"}], rows)
        self.assertTrue(text.startswith("⚠️ 玩家全村暫停"))


def _dead_farm_source() -> str:
    return Path(df.__file__).read_text(encoding="utf-8")


class SyncActionPriority(unittest.TestCase):
    def test_update_troops_runs_before_move_and_add(self):
        src = _dead_farm_source()
        tree = ast.parse(src)
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_action_prio" for t in node.targets):
                found.append(ast.literal_eval(node.value))
        self.assertEqual(len(found), 1)
        prio = found[0]
        self.assertLess(prio["update_troops"], prio["move"])
        self.assertLess(prio["move"], prio["add"])

    def test_priority_is_defined_outside_the_deactivate_loop(self):
        # 6e5d7f3 indented the assignment inside the pass-4a loop, whose `continue` skipped it when
        # no village had deactivate/delete actions (live 21:12 result error: free variable _action_prio).
        lines = _dead_farm_source().splitlines()
        assign = next(i for i, l in enumerate(lines) if l.strip().startswith("_action_prio ="))
        loop = next(i for i in range(assign, len(lines)) if lines[i].strip() == "for vid, splan in sync_plans.items():"
                    and "rest_actions" in lines[i + 1])
        indent = lambda s: len(s) - len(s.lstrip())
        self.assertEqual(indent(lines[assign]), indent(lines[loop]))
        for i in range(assign + 1, loop):
            self.assertLessEqual(indent(lines[i]) if lines[i].strip() else 99, indent(lines[loop]))


class TroopEditUiVerifies(unittest.TestCase):
    def test_update_uses_visible_dialog_and_verifies_saved_troops(self):
        src = textwrap.dedent(inspect.getsource(df._update_slot_troops_ui))
        doc = ast.get_docstring(ast.parse(src).body[0]) or ""
        src = src.replace(doc, "")
        self.assertIn("getClientRects", src)
        self.assertIn("_read_slot_troops_from_view", src)


if __name__ == "__main__":
    unittest.main()
