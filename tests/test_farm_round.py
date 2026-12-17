"""One whole farm round against a fake page. Checks the wiring, not the game."""

import sys
import types
import unittest

_store = types.ModuleType("travian.store")
_store.load = lambda: {"automations": {"farm_list": {}}}
_store.update = lambda mutator: None
sys.modules.setdefault("travian.store", _store)
_browser = types.ModuleType("travian.browser")
_browser.WAIT_FOR_TIMEOUT_MS = 5000
_browser.browser_page = None
sys.modules.setdefault("travian.browser", _browser)

from travian.modules import farm_list as module  # noqa: E402
from travian.modules import farm_rules as rules  # noqa: E402

NOW = 1_797_500_000.0


class FakeButton:
    first = None

    def __init__(self):
        self.first = self

    def count(self):
        return 1

    def get_attribute(self, name):
        return "startFarmList"

    def inner_text(self, timeout=None):
        return "Start (3)"

    def locator(self, selector):
        return self


class FakePage:
    url = "https://example.test/building?id=16&tt=99"

    def screenshot(self, **kwargs):
        return None

    def locator(self, selector):
        return FakeButton()

    def wait_for_timeout(self, ms):
        return None


def row(list_id, x, order, active=True, icon="1", name="", troops=None, raid_at=None, y=0):
    return {
        "list_id": list_id,
        "village_id": 500,
        "slot_id": f"s{list_id}{x}",
        "x": x,
        "y": y,
        "order": order,
        "active": active,
        "active_state": "on" if active else "off",
        "icon": icon,
        "target_name": name,
        "troops": troops or {"t4": 1, "t5": 1, "t6": 1},
        "distance": 3.0,
        "raid_at": raid_at,
    }


class FarmRound(unittest.TestCase):
    def setUp(self):
        self.calls = {"close": [], "open": [], "clear": [], "click": []}
        self.slots = [
            # Non-oasis list 1: second row has a yellow sword.
            row(1, 1, 0, name="PFirst's village"),
            row(1, 2, 1, icon="2", name="WoodWarrior's village", raid_at=NOW - 300),
            row(1, -70, 2, active=False, name="Natars -70|56", y=56),
            # Oasis list 2 (first row has no name): a red open row and an off row.
            row(2, 10, 0),
            row(2, 11, 1, icon="3", raid_at=NOW - 400),
            row(2, 12, 2, active=False),
        ]
        lists = [
            {"id": 1, "name": "dead", "village_id": 500, "village": "09-3C"},
            {"id": 2, "name": "oasis-iron-brick", "village_id": 500, "village": "09-3C"},
        ]
        patches = {
            "open_farm_lists": lambda page, fresh=False: None,
            "list_farm_lists": lambda page: [dict(item) for item in lists],
            "read_player": lambda page: {"villages": {"500": {"name": "09-3C", "tribe": 7}}, "account": 6},
            "red_sword_slots": lambda page: [dict(item) for item in self.slots],
            "read_ownership_notice": lambda page: "由於所有權變更，以下目標已被停用：Natars -70|56",
            "learn_village": lambda page, village_id: {"tribe": 7, "player": {"villages": {}}},
            "_home_troops": lambda page: {"t4": 2000, "t5": 300, "t6": 300},
            "deactivate_slot": self.fake_close,
            "activate_slot": self.fake_open,
            "send_clear_wave": self.fake_clear,
            "_click_and_count_raids": self.fake_click,
            "update": lambda mutator: None,
        }
        self.saved = {name: getattr(module, name) for name in patches}
        for name, value in patches.items():
            setattr(module, name, value)

    def tearDown(self):
        for name, value in self.saved.items():
            setattr(module, name, value)

    def fake_close(self, page, list_id, slot_id):
        self.calls["close"].append(slot_id)
        return "closed"

    def fake_open(self, page, list_id, slot_id):
        self.calls["open"].append(slot_id)
        return True

    def fake_clear(self, page, *, village_id, x, y, decide):
        decision = decide(7, {"t4": 2000, "t5": 300, "t6": 300})
        self.calls["clear"].append((x, decision))
        return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}

    def fake_click(self, page, button, response_timeout=20_000):
        self.calls["click"].append(response_timeout)
        return {"raids_sent": 2, "arrivals": [{"x": 10, "y": 0, "at": NOW + 600, "failed": False}, {"x": 11, "y": 0, "at": NOW + 600, "failed": False}]}

    def test_round(self):
        patrol = {"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}}
        result = module.start_due_farm_lists(FakePage(), last_sent={}, next_due={}, patrol=patrol, rules={}, now=NOW)
        text = result["alert_text"]
        # Non-oasis yellow row switched off and reported with a link.
        self.assertIn("s12", self.calls["close"])
        self.assertIn("非綠洲羊單黃/紅劍", text)
        self.assertIn("黃劍", text)
        self.assertIn("position_details.php?x=2&y=0", text)
        # The ownership row is reported and never touched.
        self.assertIn("所有權變更", text)
        self.assertNotIn("s1-70", self.calls["close"] + self.calls["open"])
        # Oasis: the red row and one planned off row were cleared with 200 Steppe Riders + 1 Marauder.
        cleared = [x for x, _ in self.calls["clear"]]
        self.assertIn(11, cleared)
        self.assertIn(12, cleared)
        self.assertEqual(self.calls["clear"][0][1]["units"], {"t4": 200, "t6": 1})
        self.assertIn("s212", self.calls["open"])
        self.assertNotIn("s211", self.calls["close"])
        # Both lists were started.
        self.assertEqual(len(self.calls["click"]), 2)

    def test_reopened_row_is_not_closed_by_its_old_red_sword(self):
        patrol = {"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}}
        state = rules.normalize_rules({})
        module.start_due_farm_lists(FakePage(), last_sent={}, next_due={}, patrol=patrol, rules=state, now=NOW)
        saved = {}
        original = module._save_rules
        module._save_rules = lambda value: saved.update(value)
        try:
            module.start_due_farm_lists(FakePage(), last_sent={}, next_due={}, patrol=patrol, rules={}, now=NOW)
        finally:
            module._save_rules = original
        self.calls = {"close": [], "open": [], "clear": [], "click": []}
        # Next round: same old red report, the follow-up has not landed yet.
        module.start_due_farm_lists(FakePage(), last_sent={}, next_due={}, patrol=patrol, rules=saved, now=NOW + 120)
        self.assertNotIn("s211", self.calls["close"])
        self.assertNotIn(11, [x for x, _ in self.calls["clear"]])


if __name__ == "__main__":
    unittest.main()
