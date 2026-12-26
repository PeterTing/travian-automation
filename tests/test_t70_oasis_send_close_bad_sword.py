import unittest
from unittest.mock import patch

from travian.modules import farm_list as fl
from travian.modules import farm_rules as rules
from travian.modules import farm_send as fs
from travian.modules import patrol
from travian import store

NOW = 1_798_273_800.0


def _slot(list_id, slot_id, x, y, *, active=True, icon="3", raid_at=NOW - 60):
    return {
        "list_id": list_id,
        "slot_id": str(slot_id),
        "x": x,
        "y": y,
        "distance": 6.32,
        "target_name": "",
        "troops": {"t1": 1, "t6": 1},
        "active": active,
        "running": 5,
        "icon": icon,
        "raid_at": str(int(raid_at)),
    }


class TestT70OasisBadSwordClose(unittest.TestCase):
    def setUp(self):
        self.mem = {
            "automations": {
                "farm_list": {
                    "enabled": True,
                    "rules": {},
                    "send_notes": {},
                    "last_sent": {},
                    "patrol": {"villages": {"18256": {"name": "11-Teuton-2C", "tribe": 2}}},
                }
            },
            "params": {"dead_farm": {"world_speed": 1.0}},
        }
        self._orig_load = store.load
        self._orig_update = store.update
        store.load = lambda: self.mem
        store.update = lambda fn: fn(self.mem)

    def tearDown(self):
        store.load = self._orig_load
        store.update = self._orig_update

    def test_oasis_bad_sword_keys_skips_waiting_grace(self):
        lists = {"1931": {"id": "1931", "name": "brick-iron", "village_id": 18256}}
        rows_by_list = {
            "1931": [
                _slot(1931, "93247", 75, 67, icon="3", raid_at=NOW - 60),
                _slot(1931, "93248", 76, 67, icon="3", raid_at=NOW - 60),
                _slot(1931, "93249", 77, 67, icon="2", raid_at=NOW - 30),
            ]
        }
        state = {
            "grace": {
                # waiting: sent 10s ago, report still older than sent_at -> must NOT be closed
                "1931:75:67": {"sent_at": NOW - 10, "arrive": NOW + 600, "pending": False},
                # landed: report is newer than sent_at -> MUST be held/closed
                "1931:77:67": {"sent_at": NOW - 120, "arrive": NOW - 30, "pending": False},
            }
        }
        held = rules.oasis_bad_sword_keys(rows_by_list, lists, state, NOW)
        self.assertEqual(held, {"1931:76:67", "1931:77:67"})

    def test_send_round_closes_red_oasis_and_alerts_once(self):
        rows = [
            _slot(1931, "93247", 75, 67, active=True, icon="3", raid_at=NOW - 60),
            _slot(1931, "93248", 76, 67, active=True, icon="1", raid_at=NOW - 60),
        ]
        lists = [{"id": 1931, "name": "brick-iron", "village_id": 18256, "village": "11-Teuton-2C"}]
        deactivated = []
        sent = []
        alerts = []

        class Page:
            def wait_for_timeout(self, ms):
                return None

        lane = fs.SendLane(clock=lambda: NOW)
        with (
            patch.object(fl, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(fl, "list_farm_lists", lambda page: lists),
            patch.object(patrol, "red_sword_slots", lambda page: [dict(r) for r in rows]),
            patch.object(fl, "deactivate_slot", lambda page, lid, sid: deactivated.append((lid, sid)) or "closed"),
            patch.object(fs, "send_rows", lambda page, lid, sids, **kw: sent.append((str(lid), sorted(sids))) or {"ok": True, "raids_sent": len(sids), "arrivals": []}),
        ):
            fs.send_round(Page(), lane, notify=alerts.append, clock=lambda: NOW)

        self.assertEqual(deactivated, [(1931, "93247")])
        self.assertEqual(sent, [("1931", ["93248"])])
        saved = self.mem["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["closed"]["1931:75:67"]["reason"], "sword")
        self.assertEqual(saved["closed"]["1931:75:67"]["color"], "red")
        self.assertTrue(any(k.startswith("oasis_red:1931:75:67:") for k in saved["notified"]))
        self.assertEqual(len(alerts), 1)
        self.assertIn("75|67", alerts[0])

    def test_send_round_uses_clearing_wait_when_wave_in_flight(self):
        rows = [_slot(1931, "93247", 75, 67, active=True, icon="3", raid_at=NOW - 60)]
        lists = [{"id": 1931, "name": "brick-iron", "village_id": 18256, "village": "11-Teuton-2C"}]
        self.mem["automations"]["farm_list"]["rules"] = {
            "clearing_waves": {
                "18256:1931:75:67:1": {
                    "village": "18256",
                    "row_key": "1931:75:67",
                    "sent_at": NOW - 60,
                    "lands_at": NOW + 600,
                    "return_at": NOW + 1200,
                }
            }
        }
        deactivated = []
        alerts = []

        class Page:
            def wait_for_timeout(self, ms):
                return None

        lane = fs.SendLane(clock=lambda: NOW)
        with (
            patch.object(fl, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(fl, "list_farm_lists", lambda page: lists),
            patch.object(patrol, "red_sword_slots", lambda page: [dict(r) for r in rows]),
            patch.object(fl, "deactivate_slot", lambda page, lid, sid: deactivated.append((lid, sid)) or "closed"),
            patch.object(fs, "send_rows", lambda *a, **kw: {"ok": True, "raids_sent": 0, "arrivals": []}),
        ):
            fs.send_round(Page(), lane, notify=alerts.append, clock=lambda: NOW)

        self.assertEqual(deactivated, [(1931, "93247")])
        saved = self.mem["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["closed"]["1931:75:67"]["reason"], "clearing_wait")
        self.assertEqual(alerts, [])

    def test_save_rules_merges_send_lane_closed_and_notified(self):
        self.mem["automations"]["farm_list"]["rules"] = {
            "closed": {
                "1931:75:67": {"reason": "sword", "at": NOW + 20, "color": "red"},
                "1931:76:67": {"reason": "sword", "at": NOW - 100, "color": "red"},
            },
            "notified": {"oasis_red:1931:75:67:1": NOW + 20},
        }
        check_state = rules.normalize_rules(
            {
                "closed": {},
                "notified": {"oasis_red:898:159:140:1": NOW},
                "row_opened_at": {"1931:76:67": NOW - 10},
            }
        )
        with patch.object(fl, "update", lambda fn: fn(self.mem)):
            fl._save_rules(check_state)
        saved = self.mem["automations"]["farm_list"]["rules"]
        # New close from send lane preserved; old close for reopened row NOT resurrected.
        self.assertIn("1931:75:67", saved["closed"])
        self.assertNotIn("1931:76:67", saved["closed"])
        self.assertIn("oasis_red:1931:75:67:1", saved["notified"])
        self.assertIn("oasis_red:898:159:140:1", saved["notified"])


if __name__ == "__main__":
    unittest.main()
