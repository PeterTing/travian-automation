
import unittest
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory

from travian.automations import dead_farm as dfa
from travian.modules import manual_farm_optimizer as mfo
from travian.modules.dead_farm_map import DeadFarmStore

SERVER = "https://example.travian.test"


def mslot(list_id, slot_id, tvid, x, y, *, svid=18256, at=1797800000, haul=10, icon="1", active=True, booty=None, cap=300, lname=None):
    s = {
        "list_id": list_id, "slot_id": slot_id, "target_id": tvid, "x": x, "y": y,
        "village_id": svid, "raid_at": str(at) if at else "", "last_raid_haul": haul,
        "last_raid_booty_max": cap, "icon": icon, "active": active, "troops": {"t1": 5},
    }
    if lname:
        s["list_name"] = lname
    if booty is not None:
        s["total_booty"] = booty
    return s


class SlotIngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "df.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, tvid):
        with self.store._connect() as c:
            return c.execute("SELECT * FROM raid_history WHERE village_id = ?", (tvid,)).fetchall()

    def test_ingests_slots_of_every_source_village_without_target_cap(self):
        lists = [{"id": 1, "name": "auto-dead-probe", "village_id": 17314},
                 {"id": 2, "name": "auto-dead-probe", "village_id": 18256},
                 {"id": 3, "name": "auto-dead-1-10", "village_id": 18256}]
        slots = [mslot(1, 1000 + i, 5000 + i, i, 1, svid=17314) for i in range(100)]
        slots += [mslot(2, 2000 + i, 18058 if i == 0 else 20000 + i, 6 if i == 0 else i, -20, svid=18256, haul=0) for i in range(30)]
        slots += [mslot(3, 3000 + i, 30000 + i, i, -50, svid=18256) for i in range(9)]
        seen = set()
        n = dfa.ingest_managed_slot_last_raids(self.store, SERVER, lists, slots, {}, now=1.0, recorded_tvids=seen)
        self.assertEqual(n, 139)
        self.assertEqual(len(self.rows(18058)), 1)
        self.assertEqual(self.rows(18058)[0]["source_village_id"], 18256)
        self.assertEqual(len(self.rows(30008)), 1)
        self.assertIn(18058, seen)
        # idempotent on the next cycle
        self.assertEqual(dfa.ingest_managed_slot_last_raids(self.store, SERVER, lists, slots, {}, now=2.0), 0)

    def test_same_last_raid_on_list_copies_is_recorded_once(self):
        lists = [{"id": 1, "name": "auto-dead-probe", "village_id": 17314},
                 {"id": 2, "name": "auto-dead-1-10", "village_id": 17314}]
        slots = [mslot(1, 11, 6457, -64, 69, svid=17314, haul=0, active=False),
                 mslot(2, 12, 6457, -64, 69, svid=17314, haul=0, active=True)]
        n = dfa.ingest_managed_slot_last_raids(self.store, SERVER, lists, slots, {}, now=1.0)
        self.assertEqual(n, 1)
        self.assertEqual(len(self.rows(6457)), 1)

    def test_skips_manual_lists_and_rows_without_raid(self):
        # Manual non-oasis lists are raid evidence too; oasis / observation lists and rows without raid are skipped.
        lists = [{"id": 1, "name": "dead", "village_id": 17314},
                 {"id": 2, "name": "auto-dead-probe", "village_id": 17314},
                 {"id": 3, "name": "oasis-1", "village_id": 17314},
                 {"id": 4, "name": "觀察", "village_id": 17314}]
        slots = [mslot(1, 11, 700, 1, 1), mslot(2, 12, 701, 2, 2, at=None),
                 mslot(3, 13, 702, 3, 3), mslot(4, 14, 703, 4, 4)]
        self.assertEqual(dfa.ingest_managed_slot_last_raids(self.store, SERVER, lists, slots, {}, now=1.0), 1)
        self.assertEqual(len(self.rows(700)), 1)


class SummaryDedupeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "df.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_duplicate_copy_of_one_zero_raid_counts_once(self):
        self.store.record_raid(SERVER, 6457, haul_total=20, carry_capacity=75, sword_color="green", raided_at=1797807939.0)
        self.store.record_raid(SERVER, 6457, haul_total=0, carry_capacity=75, sword_color="green", farm_list_name="auto-dead-probe", raided_at=1797809181.0)
        self.store.record_raid(SERVER, 6457, haul_total=0, carry_capacity=75, sword_color="green", farm_list_name="auto-dead-1-10", raided_at=1797809181.0)
        item = self.store.raid_sword_summary(SERVER)[6457]
        self.assertEqual(item["trailing_green_zero"], 1)
        self.assertTrue(item["confirmed_green_haul"])

    def test_two_distinct_zero_raids_still_count_two(self):
        self.store.record_raid(SERVER, 1, haul_total=0, carry_capacity=75, sword_color="green", raided_at=1797809100.0)
        self.store.record_raid(SERVER, 1, haul_total=0, carry_capacity=75, sword_color="green", raided_at=1797809181.0)
        self.assertEqual(self.store.raid_sword_summary(SERVER)[1]["trailing_green_zero"], 2)

    def test_overview_rows_sharing_cycle_time_are_not_collapsed(self):
        t = 1797809181.123456
        for _ in range(2):
            self.store.record_raid(SERVER, 2, haul_total=0, carry_capacity=75, sword_color="green", raided_at=t)
        self.assertEqual(self.store.raid_sword_summary(SERVER)[2]["trailing_green_zero"], 2)


class TotalBootyTests(unittest.TestCase):
    def test_reads_total_booty(self):
        self.assertEqual(dfa._slot_total_booty({"total_booty": {"raids": 15, "booty": 0}}), (15, 0))
        self.assertEqual(dfa._slot_total_booty({"totalBooty": {"raids": 3, "booty": 9}}), (3, 9))
        self.assertIsNone(dfa._slot_total_booty({}))


if __name__ == "__main__":
    unittest.main()



class _EditPage:
    """Minimal page: menu opens on DOM menu click, Edit entry clicked from live DOM."""

    def __init__(self, menu_ok=True, edit_ok=True):
        self.menu_ok = menu_ok
        self.edit_ok = edit_ok
        self.menu_open = False
        self.edit_dom_clicks = 0
        self.playwright_edit_clicks = 0
        self.keyboard = self

    def press(self, key):
        self.menu_open = False

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js, arg=None):
        if "openContextMenu" in js:
            if self.menu_ok:
                self.menu_open = True
            return self.menu_ok
        if "button.entry.edit" in js:
            if self.menu_open and self.edit_ok:
                self.edit_dom_clicks += 1
                self.menu_open = False
                return True
            return False
        return None

    def evaluate_handle(self, js, arg=None):
        page = self

        class H:
            def as_element(self_inner):
                return None
        return H()

    def locator(self, sel):
        page = self

        class L:
            @property
            def first(self_inner):
                return self_inner

            def count(self_inner):
                if "button.entry.edit" in sel:
                    return 1 if page.menu_open else 0
                if "dialog" in sel:
                    return 0
                return 1

            def click(self_inner, timeout=None, force=None):
                if "button.entry.edit" in sel:
                    page.playwright_edit_clicks += 1
                    raise TimeoutError("stale edit entry")
                if "openContextMenu" in sel:
                    if page.menu_ok:
                        page.menu_open = True
                        return
                    raise TimeoutError("menu")

            def scroll_into_view_if_needed(self_inner, timeout=None):
                pass

            def evaluate(self_inner, js, arg=None):
                if not page.menu_ok:
                    raise RuntimeError("detached")
                return None

            def locator(self_inner, s):
                return self_inner
        return L()


class EditClickDomFirstTests(unittest.TestCase):
    def setUp(self):
        # These tests exercise the underlying menu driver; gateway tests cover validation.
        p = patch("travian.modules.troop_gateway.execute", side_effect=lambda page, list_id, **kw: kw["write"](kw["target"]))
        p.start()
        self.addCleanup(p.stop)

    def _run(self, page):
        from travian.modules import farm_list as fl
        from travian.automations import dead_farm as _dfa
        with patch.object(fl, "_dismiss_context_menu", lambda p: None), \
             patch.object(fl, "_ensure_farm_list_expanded", lambda p, lid: True), \
             patch.object(_dfa, "_dismiss_open_dialogs", lambda p: None), \
             patch.object(fl, "open_farm_lists", lambda p, fresh=False: None):
            from travian.modules.farm_manager import role
            with role("manager"):
                return mfo._edit_manual_slot_troops_ui(page, 1, 55, unit="t1", troops=3)

    def test_edit_entry_clicked_from_live_dom_without_playwright_click(self):
        page = _EditPage()
        ok, why = self._run(page)
        self.assertEqual(page.edit_dom_clicks, 1)
        self.assertEqual(page.playwright_edit_clicks, 0)
        self.assertEqual(why, "no_dialog_with_unit_input")

    def test_menu_failure_reloads_farm_list_once_then_reports(self):
        from travian.modules import farm_list as fl
        page = _EditPage(menu_ok=False)
        calls = []
        from travian.automations import dead_farm as _dfa
        with patch.object(fl, "_dismiss_context_menu", lambda p: None), \
             patch.object(fl, "_ensure_farm_list_expanded", lambda p, lid: True), \
             patch.object(_dfa, "_dismiss_open_dialogs", lambda p: None), \
             patch.object(fl, "open_farm_lists", lambda p, fresh=False: calls.append(fresh)), \
             patch.object(mfo, "_scroll_slot_into_dom", lambda *a, **k: False):
            from travian.modules.farm_manager import role
            with role("manager"):
                ok, why = mfo._edit_manual_slot_troops_ui(page, 1, 55, unit="t1", troops=3)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("menu_click:"))
        self.assertEqual(calls, [True])
