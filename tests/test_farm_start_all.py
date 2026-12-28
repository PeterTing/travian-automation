import unittest
from unittest.mock import patch

from travian.modules.farm_list_ui import (
    _parse_start_all_send_payload,
    is_oasis_ordered_first,
)
from travian.modules.farm_rules import SEND_EARLIEST_SECONDS, normalize_rules, row_key
from travian.modules.farm_send import can_use_start_all


def _slot(list_id: str, slot_id: str, x: int, y: int, *, active: bool = True, is_oasis: bool = False):
    return {
        "list_id": list_id,
        "slot_id": slot_id,
        "x": x,
        "y": y,
        "active": active,
        "is_oasis": is_oasis,
        "troops": {"t4": 5},
    }


class TestFarmStartAll(unittest.TestCase):
    def test_is_oasis_ordered_first_true_and_false(self):
        lists = {
            "898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059, "sort_index": 1},
            "2011": {"id": "2011", "name": "11 mins timer", "village_id": 18059, "sort_index": 2},
        }
        rows = {
            "898": [_slot("898", "1", 10, 10, is_oasis=True)],
            "2011": [_slot("2011", "2", 20, 20, is_oasis=False)],
        }
        ok, moves = is_oasis_ordered_first(lists, rows)
        self.assertTrue(ok)
        self.assertEqual(moves, [])

        # Swap sort_index so non-oasis sits above oasis.
        lists["898"]["sort_index"] = 4
        lists["2011"]["sort_index"] = 1
        ok2, moves2 = is_oasis_ordered_first(lists, rows)
        self.assertFalse(ok2)
        self.assertEqual(len(moves2), 1)
        self.assertEqual(moves2[0]["oasis_list_id"], "898")
        self.assertEqual(moves2[0]["target_list_id"], "2011")

    def test_can_use_start_all_safety_gates(self):
        now = 1_800_000_000.0
        lists = {
            "898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059, "sort_index": 1},
            "2011": {"id": "2011", "name": "11 mins timer", "village_id": 18059, "sort_index": 2},
        }
        s1 = _slot("898", "1", 10, 10, is_oasis=True)
        s2 = _slot("2011", "2", 20, 20, is_oasis=False)
        standby_inactive = _slot("2259", "9", 30, 30, active=False, is_oasis=False)
        rows = {"898": [s1], "2011": [s2]}
        due = [{"list_id": "898", "slots": [s1]}, {"list_id": "2011", "slots": [s2]}]
        state = normalize_rules({"row_sent": {row_key(s1): now - 620, row_key(s2): now - 620}})

        # Clean pass
        ok, why = can_use_start_all(
            lists, [s1, s2, standby_inactive], rows, due, state, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertTrue(ok, why)

        # Gate 1: standby list has an active slot -> MUST block
        standby_active = _slot("2259", "9", 30, 30, active=True, is_oasis=False)
        ok, why = can_use_start_all(
            lists, [s1, s2, standby_active], rows, due, state, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertFalse(ok)
        self.assertIn("standby_active", why)

        # Gate 2: disabled village list has active slot -> MUST block
        ok, why = can_use_start_all(
            lists, [s1, s2], rows, due, state, now,
            send_blocked=set(), disabled_lids={"2011"},
        )
        self.assertFalse(ok)
        self.assertIn("disabled_village_active", why)

        # Gate 3: active slot in send_blocked (e.g. grace / bad sword / clearing_wait) -> MUST block
        ok, why = can_use_start_all(
            lists, [s1, s2], rows, due, state, now,
            send_blocked={row_key(s1)}, disabled_lids=set(),
        )
        self.assertFalse(ok)
        self.assertIn("blocked_active", why)

        # Gate 4a: aligned lists sent < 600s ago -> MUST block
        state_fresh = normalize_rules({"row_sent": {row_key(s1): now - 620, row_key(s2): now - (SEND_EARLIEST_SECONDS - 10)}})
        ok, why = can_use_start_all(
            lists, [s1, s2], rows, due, state_fresh, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertFalse(ok)
        self.assertIn("too_fresh_min_age", why)

        # Gate 4b: staggered lists (>60s spread) with median >= 540s -> allowed once to converge
        state_stagger = normalize_rules({"row_sent": {row_key(s1): now - 620, row_key(s2): now - 20}})
        ok, why = can_use_start_all(
            lists, [s1, s2], rows, due, state_stagger, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertTrue(ok, why)

        # Gate 4c: staggered lists with median < 540s -> wait
        s3 = _slot("2011", "3", 21, 21, is_oasis=False)
        rows3 = {"898": [s1], "2011": [s2, s3]}
        state_stagger_wait = normalize_rules({"row_sent": {row_key(s1): now - 620, row_key(s2): now - 100, row_key(s3): now - 50}})
        ok, why = can_use_start_all(
            lists, [s1, s2, s3], rows3, due, state_stagger_wait, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertFalse(ok)
        self.assertIn("stagger_median_age", why)

        # Gate 5: oasis list not above non-oasis list -> MUST block
        lists_bad = {
            "898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059, "sort_index": 4},
            "2011": {"id": "2011", "name": "11 mins timer", "village_id": 18059, "sort_index": 1},
        }
        ok, why = can_use_start_all(
            lists_bad, [s1, s2], rows, due, state, now,
            send_blocked=set(), disabled_lids=set(),
        )
        self.assertFalse(ok)
        self.assertIn("oasis_not_first", why)

    def test_parse_start_all_send_payload(self):
        lid, res = _parse_start_all_send_payload({
            "lists": [{
                "id": 898,
                "targets": [
                    {"id": 101, "arrival": 1800001000},
                    {"id": 102, "error": "沒有足夠的軍隊"},
                ],
            }]
        })
        self.assertEqual(lid, "898")
        self.assertTrue(res["ok"])
        self.assertEqual(res["raids_sent"], 1)
        self.assertEqual(res["arrivals"]["101"], 1800001000)
        self.assertIsNone(res["arrivals"]["102"])
        self.assertIn("沒有足夠的軍隊", res["reason"])


if __name__ == "__main__":
    unittest.main()


class TestFastEditSlotInPageDriver(unittest.TestCase):
    def test_single_ipc_fast_path_succeeds_and_records_timing(self) -> None:
        from travian.modules.farm_list_ui import (
            _FAST_EDIT_SLOT_JS,
            edit_slot_troops_ui,
            reset_ui_timing,
            format_ui_timing,
        )

        calls: list[tuple[str, dict]] = []

        class _FastPage:
            def evaluate(self, script, arg=None):
                calls.append((script, arg))
                if script is _FAST_EDIT_SLOT_JS:
                    return {
                        "ok": True,
                        "reason": "",
                        "timings": {
                            "dismiss_ms": 12.0,
                            "expand_ms": 18.0,
                            "scroll_ms": 25.0,
                            "menu_ms": 120.0,
                            "dialog_ms": 95.0,
                            "set_ms": 8.0,
                            "save_ms": 15.0,
                            "close_ms": 140.0,
                            "verify_ms": 60.0,
                            "total_ms": 493.0,
                        },
                    }
                raise AssertionError("Should not invoke fallback evaluate calls")

        reset_ui_timing()
        ok, why = edit_slot_troops_ui(
            _FastPage(),
            2236,
            99901,
            target_map={"t1": 6},
            verify_dom=True,
            verify_dom_fn=lambda _p, _sid: {"t1": 6},
        )
        self.assertTrue(ok)
        self.assertEqual(why, "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["listId"], 2236)
        self.assertEqual(calls[0][1]["slotId"], "99901")
        self.assertEqual(calls[0][1]["targetMap"], {"t1": 6})
        self.assertTrue(calls[0][1]["verifyDom"])
        summary = format_ui_timing()
        self.assertIn("edits=1", summary)
        self.assertIn("menu=120ms", summary)
        self.assertIn("verify=60ms", summary)

    def test_fast_path_fallback_on_miss(self) -> None:
        from travian.modules.farm_list_ui import _FAST_EDIT_SLOT_JS, edit_slot_troops_ui

        fast_called = []

        class _MissPage:
            def evaluate(self, script, arg=None):
                if script is _FAST_EDIT_SLOT_JS:
                    fast_called.append(True)
                    return {"ok": False, "reason": "no_wrapper", "fallback": True}
                return False

            def locator(self, _sel):
                class _EmptyLoc:
                    @property
                    def first(self):
                        return self

                    def count(self):
                        return 0

                return _EmptyLoc()

            def wait_for_timeout(self, _ms):
                pass

        ok, why = edit_slot_troops_ui(
            _MissPage(),
            2236,
            99902,
            target_map={"t6": 4},
            allow_reload=False,
        )
        self.assertEqual(len(fast_called), 1)
        self.assertFalse(ok)
        self.assertTrue(bool(why))
