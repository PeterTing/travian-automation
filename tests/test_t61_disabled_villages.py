from __future__ import annotations

import unittest
from unittest.mock import patch

from travian.modules import farm_rules
from travian.modules.runtime_config import get_param, set_param_in_config


LISTS = [
    {"id": 14, "name": "oasis", "village_id": 11607, "village": "00-1C"},
    {"id": 2266, "name": "觀察", "village_id": 11607, "village": "00-1C"},
    {"id": 225, "name": "dead - cav<20", "village_id": 11607, "village": "00-1C"},
    {"id": 483, "name": "oasis-1", "village_id": 17314, "village": "08"},
    {"id": 1181, "name": "dead", "village_id": 18268, "village": "02"},
    {"id": 2168, "name": "dead", "village_id": 7739, "village": "21-2C"},
]


class TestT61DisabledVillages(unittest.TestCase):
    def test_default_is_empty_and_param_registered(self):
        self.assertEqual(get_param({"params": {}}, "farm.disabled_villages"), "")
        cfg = {"params": {"farm": {}}}
        set_param_in_config(cfg, "farm.disabled_villages", "00-1C")
        self.assertEqual(cfg["params"]["farm"]["disabled_villages"], "00-1C")

    def test_match_by_name_prefix_and_id(self):
        for raw in ("00-1C", "00", "11607"):
            toks = farm_rules.parse_disabled_villages(raw)
            self.assertEqual(farm_rules.disabled_farm_list_ids(LISTS, toks), {"14", "2266", "225"}, raw)
        self.assertEqual(farm_rules.disabled_farm_list_ids(LISTS, set()), set())
        # "2" must not swallow "02" or "21-2C"
        self.assertEqual(farm_rules.disabled_farm_list_ids(LISTS, {"2"}), set())
        self.assertEqual(farm_rules.disabled_farm_list_ids(LISTS, {"21"}), {"2168"})

    def test_send_round_never_sends_disabled_village_rows(self):
        from travian.modules import dead_farm_map, farm_list, farm_send, patrol
        import travian.store as store_mod

        now = 1_798_160_000.0
        lists = [dict(LISTS[0], sort_index=0), dict(LISTS[3], sort_index=1)]
        rows = [
            {"list_id": 14, "slot_id": "1778", "x": -114, "y": 100, "active": True, "order": 1,
             "target_name": "", "troops": {"t5": 2}, "is_oasis": True},
            {"list_id": 14, "slot_id": "1783", "x": -113, "y": 99, "active": True, "order": 2,
             "target_name": "", "troops": {"t5": 2}, "is_oasis": True},
            {"list_id": 483, "slot_id": "9001", "x": -70, "y": 56, "active": True, "order": 1,
             "target_name": "", "troops": {"t5": 2}, "is_oasis": True},
        ]
        mem = {"params": {"farm": {"disabled_villages": "00-1C"}},
               "automations": {"farm_list": {"enabled": True, "rules": {}, "send_notes": {}, "last_sent": {}}}}

        class _Page:
            def wait_for_timeout(self, ms):
                return None

        class _Rng:
            def uniform(self, a, b):
                return a

            def randint(self, a, b):
                return a

        sent = []

        def fake_send(page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
            sent.append((str(list_id), sorted(slot_ids), allow_whole_list))
            return {"ok": True, "raids_sent": len(slot_ids), "arrivals": []}

        def fake_update(fn):
            fn(mem)
            return mem

        with patch.object(store_mod, "load", lambda: mem), \
                patch.object(store_mod, "update", fake_update), \
                patch.object(farm_list, "open_farm_lists", lambda page, fresh=False: None), \
                patch.object(farm_list, "list_farm_lists", lambda page: list(lists)), \
                patch.object(farm_list, "fill_missing_rows", lambda page, ls, sl: sl), \
                patch.object(patrol, "red_sword_slots", lambda page: [dict(r) for r in rows]), \
                patch.object(farm_send, "send_rows", fake_send), \
                patch.object(dead_farm_map, "DEFAULT_DB_PATH", "/nonexistent/t61.sqlite3"):
            lane = farm_send.SendLane(clock=lambda: now)
            farm_send.send_round(_Page(), lane, notify=lambda t: None, clock=lambda: now, rng=_Rng())
            # Start all would include every active row, so it must not be pressed.
            self.assertEqual(sent, [])
            for row in rows:
                if row["list_id"] == 14:
                    row["active"] = False
            lists[0]["sort_index"] = 0
            lists[1]["sort_index"] = 1
            farm_send.send_round(_Page(), lane, notify=lambda t: None, clock=lambda: now + 60, rng=_Rng())
            self.assertEqual([s[0] for s in sent], ["483"])
            sent.clear()
            lane2 = farm_send.SendLane(clock=lambda: now)
            lane2.whole_list_only = True
            farm_send.send_round(_Page(), lane2, notify=lambda t: None, clock=lambda: now, rng=_Rng())
            self.assertNotIn("14", [s[0] for s in sent])


if __name__ == "__main__":
    unittest.main()
