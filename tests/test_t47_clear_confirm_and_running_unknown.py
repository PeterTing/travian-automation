import unittest

from travian.automations.dead_farm import _slot_has_running_attacks
from travian.modules import patrol


class FakeLocator:
    def __init__(self, page):
        self.page = page

    @property
    def first(self):
        return self

    def wait_for(self, timeout=0):
        return None


class FakePage:
    def __init__(self, rows):
        self.rows = rows
        self.urls = []

    def goto(self, url, wait_until=None):
        self.urls.append(url)

    def locator(self, sel):
        return FakeLocator(self)

    def wait_for_timeout(self, ms):
        return None

    def evaluate(self, js):
        return self.rows


class OutgoingRaidTests(unittest.TestCase):
    def test_outgoing_clearing_raid_detected(self):
        page = FakePage(["09-3C 掠奪未被佔領的綠洲 \u202d(\u202d74\u202c|\u202d\u2212\u202d67\u202c)\u202c 在 1:30:00 時"])
        self.assertIs(patrol.outgoing_raid_to(page, 18818, 74, -67), True)

    def test_returning_wave_does_not_count(self):
        page = FakePage(["09-3C 由 未被佔領的綠洲 (74|-67) 歸來"])
        self.assertIs(patrol.outgoing_raid_to(page, 18818, 74, -67), False)

    def test_other_oasis_does_not_count(self):
        page = FakePage(["09-3C 掠奪未被佔領的綠洲 (71|-64)"])
        self.assertIs(patrol.outgoing_raid_to(page, 18818, 74, -67), False)

    def test_unreadable_movements_return_none(self):
        self.assertIsNone(patrol.outgoing_raid_to(FakePage(None), 18818, 74, -67))


class RunningUnknownTests(unittest.TestCase):
    def test_dom_filled_row_counts_as_running(self):
        self.assertTrue(_slot_has_running_attacks({"active": False, "running_known": False}))

    def test_view_data_row_without_waves_is_not_running(self):
        self.assertFalse(_slot_has_running_attacks({"active": False, "running": 0, "is_running": False}))

    def test_view_data_running_row(self):
        self.assertTrue(_slot_has_running_attacks({"running": 3, "is_running": True}))


if __name__ == "__main__":
    unittest.main()
