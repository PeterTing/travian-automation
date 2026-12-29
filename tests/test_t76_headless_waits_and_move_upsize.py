"""Regression tests for headless farm-list waits, send_rows click budget, and full-bag move upsize priority."""

from __future__ import annotations

import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from travian.automations.dead_farm import _order_sync_actions_fairly
from travian.modules import farm_list, farm_rules, farm_send
from travian.modules.dead_farm_sync import TieredSlotAction


class _FakeLocator:
    def __init__(self, *, wait_results=None, count_values=None, click_exc=None, scroll_exc=None, attrs=None):
        self._wait_results = list(wait_results or [])
        self._count_values = list(count_values or [0])
        self._click_exc = click_exc
        self._scroll_exc = scroll_exc
        self._attrs = dict(attrs or {})
        self.wait_timeouts = []
        self.click_calls = []
        self.eval_calls = []
        self.scroll_calls = []

    @property
    def first(self):
        return self

    def wait_for(self, timeout=None, state=None):
        self.wait_timeouts.append(timeout)
        if self._wait_results:
            res = self._wait_results.pop(0)
            if isinstance(res, Exception):
                raise res
            return res
        return None

    def count(self):
        if len(self._count_values) > 1:
            return self._count_values.pop(0)
        return self._count_values[0]

    def scroll_into_view_if_needed(self, timeout=None):
        self.scroll_calls.append(timeout)
        if self._scroll_exc:
            raise self._scroll_exc

    def click(self, timeout=None, force=None):
        self.click_calls.append((timeout, force))
        if self._click_exc:
            raise self._click_exc

    def evaluate(self, script):
        self.eval_calls.append(script)
        return None

    def get_attribute(self, name):
        return self._attrs.get(name, "")

    def locator(self, selector):
        return self._attrs.get(f"child:{selector}", _FakeLocator())


class _FakePage:
    def __init__(self, locators, url="https://rog.x1.asia.travian.com/building?id=16&tt=99"):
        self._locators = locators
        self.url = url
        self.waits = []
        self.screenshots = []

    def locator(self, selector):
        return self._locators.get(selector, _FakeLocator())

    def wait_for_timeout(self, ms):
        self.waits.append(ms)

    def screenshot(self, path=None, full_page=False):
        self.screenshots.append(path)


class HeadlessFarmListOpenTests(unittest.TestCase):
    def test_open_farm_lists_succeeds_when_attached_after_wait_timeout(self):
        rally = _FakeLocator(wait_results=[TimeoutError("slow")], count_values=[1])
        page = _FakePage({"#rallyPointFarmList": rally})
        gotos = []
        with patch.object(farm_list, "gold_club_activated", return_value=True), \
             patch.object(farm_list, "_goto", side_effect=lambda p, u: gotos.append(u)):
            farm_list.open_farm_lists(page, fresh=True)
        self.assertEqual(len(gotos), 1)
        self.assertEqual(rally.wait_timeouts, [farm_list.FARM_LIST_OPEN_TIMEOUT_MS])
        self.assertEqual(page.screenshots, [])

    def test_open_farm_lists_retries_once_before_succeeding(self):
        rally = _FakeLocator(wait_results=[TimeoutError("first"), None], count_values=[0, 1])
        wrapper = _FakeLocator(count_values=[0])
        page = _FakePage({"#rallyPointFarmList": rally, ".farmListWrapper": wrapper})
        gotos = []
        with patch.object(farm_list, "gold_club_activated", return_value=True), \
             patch.object(farm_list, "_goto", side_effect=lambda p, u: gotos.append(u)):
            farm_list.open_farm_lists(page, fresh=True)
        self.assertEqual(len(gotos), 2)
        self.assertEqual(len(page.waits), 1)
        self.assertEqual(page.screenshots, [])

    def test_open_farm_lists_raises_after_two_failed_attempts(self):
        rally = _FakeLocator(wait_results=[TimeoutError("1"), TimeoutError("2")], count_values=[0, 0])
        wrapper = _FakeLocator(count_values=[0, 0])
        page = _FakePage({"#rallyPointFarmList": rally, ".farmListWrapper": wrapper})
        gotos = []
        with patch.object(farm_list, "gold_club_activated", return_value=True), \
             patch.object(farm_list, "_goto", side_effect=lambda p, u: gotos.append(u)):
            with self.assertRaises(RuntimeError) as ctx:
                farm_list.open_farm_lists(page, fresh=True)
        self.assertIn("farm list page missing", str(ctx.exception))
        self.assertEqual(len(gotos), 2)
        self.assertEqual(page.screenshots, ["/tmp/farm-open-fail.png"])

    def test_deactivate_row_falls_back_to_js_click_when_scroll_and_click_timeout(self):
        menu = _FakeLocator(
            count_values=[1],
            scroll_exc=TimeoutError("scroll slow"),
            click_exc=TimeoutError("click slow"),
        )
        slot_input = _FakeLocator(count_values=[1], attrs={"data-slot-id": "999"})
        row = _FakeLocator(
            count_values=[1],
            attrs={
                "class": "slot",
                "child:input[name=\"selectOne\"]": slot_input,
                "child:td.openContextMenu a": menu,
            },
        )
        btn = _FakeLocator(count_values=[1], click_exc=TimeoutError("btn click slow"))
        disabled = _FakeLocator(wait_results=[None])
        page = _FakePage({
            ".contextMenuWrapper": _FakeLocator(count_values=[0]),
            ".contextMenuWrapper button.entry.deactivate": btn,
            'tr.slot.disabled:has(input[data-slot-id="999"])': disabled,
        })
        res = farm_list._deactivate_row(page, row)
        self.assertEqual(res, {"slot_id": "999"})
        self.assertEqual(menu.eval_calls, ["el => el.click()"])
        self.assertEqual(btn.eval_calls, ["el => el.click()"])


class SendRowsClickBudgetTests(unittest.TestCase):
    def test_send_request_timeout_preserves_11_minute_kpi(self):
        worst = (
            farm_rules.SEND_HARD_SECONDS
            + farm_send.SEND_REQUEST_TIMEOUT_MS / 1000.0
            + farm_send.TIMEOUT_RETRY_SECONDS[1]
        )
        self.assertLess(worst, farm_rules.ROW_LIMIT_SECONDS)

    def test_send_rows_scrolls_before_expect_request_and_caps_click_timeout(self):
        events = []
        button = _FakeLocator(count_values=[1], click_exc=TimeoutError("slow click"))
        orig_scroll = button.scroll_into_view_if_needed
        def _rec_scroll(timeout=None):
            events.append(("scroll", timeout))
            return orig_scroll(timeout=timeout)
        button.scroll_into_view_if_needed = _rec_scroll

        orig_eval = button.evaluate
        def _rec_eval(script):
            events.append(("eval", script))
            return orig_eval(script)
        button.evaluate = _rec_eval

        wrapper = _FakeLocator(attrs={"child:.farmListHeader button.startFarmList": button})

        class _FakeSendPage:
            def __init__(self):
                self._route_cb = None

            def route(self, pattern, cb):
                self._route_cb = cb

            def unroute(self, pattern, cb):
                self._route_cb = None

            @contextmanager
            def expect_request(self, pattern, timeout=None):
                events.append(("expect_request", timeout))
                fake_resp = SimpleNamespace(json=lambda: {"raids": [{"slotId": "10", "failed": False}]})
                fake_req = SimpleNamespace(
                    post_data_json={"action": "startFarmList", "lists": [{"id": 7, "targets": [10]}]},
                    response=lambda: fake_resp,
                )
                yield SimpleNamespace(value=fake_req)
                if self._route_cb:
                    self._route_cb(SimpleNamespace(continue_=lambda: None, abort=lambda: None), fake_req)

            def wait_for_timeout(self, ms):
                pass

        page = _FakeSendPage()
        with patch.object(farm_list, "_ensure_farm_list_expanded", return_value=True), \
             patch.object(farm_list, "_farm_list_wrapper", return_value=wrapper), \
             patch.object(farm_list, "_raids_from_send", return_value={"raids_sent": 1, "arrivals": []}), \
             patch.object(farm_send, "_select_only", return_value={"missing": [], "checked": ["10"], "before": []}), \
             patch.object(farm_send, "check_send_body", return_value={"ok": True, "whole": False}):
            out = farm_send.send_rows(page, 7, ["10"], timeout_ms=4_800)

        self.assertTrue(out["ok"])
        self.assertEqual(events[0][0], "scroll")
        self.assertEqual(events[1], ("expect_request", 4_800))
        self.assertEqual(button.click_calls, [(1_500, True)])
        self.assertEqual(events[2], ("eval", "node => node.click()"))


class FullBagMoveUpsizeOrderTests(unittest.TestCase):
    def test_probe_to_tier_move_in_full_upsize_vids_is_prioritized_in_upsizes(self):
        move_upsize = TieredSlotAction(
            action="move",
            village_id=15306,
            x=-6,
            y=-24,
            from_list="auto-dead-probe",
            to_list="auto-dead-1-10",
            unit="t6",
            troops=32,
            active=True,
            efficiency_ratio=1.03,
            reason="efficiency_tier",
        )
        absent_add = TieredSlotAction(
            action="add",
            village_id=16318,
            x=19,
            y=41,
            from_list=None,
            to_list="auto-dead-probe",
            unit="t1",
            troops=2,
            active=True,
            efficiency_ratio=0.33,
            reason="probe_measure_efficiency",
        )
        routine_upd = TieredSlotAction(
            action="update_troops",
            village_id=99999,
            x=1,
            y=2,
            from_list="auto-dead-1-10",
            to_list="auto-dead-1-10",
            unit="t1",
            troops=4,
            active=True,
            efficiency_ratio=5.0,
            reason="efficiency_tier",
        )
        ordered = _order_sync_actions_fairly(
            [routine_upd, absent_add, move_upsize],
            live_slots_here={15306: {"active": True}, 99999: {"active": True}},
            full_upsize_vids={15306},
            absent_vids={16318},
            reserved_add_move=120,
        )
        self.assertEqual([a.village_id for a in ordered], [16318, 15306, 99999])


if __name__ == "__main__":
    unittest.main()
