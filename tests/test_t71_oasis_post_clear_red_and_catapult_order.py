import inspect
import unittest
from unittest.mock import patch

from travian import store
from travian.automations import dead_farm
from travian.modules import farm_list as fl
from travian.modules import farm_rules as rules
from travian.modules import farm_send as fs
from travian.modules import patrol


SENT = 1_798_275_995.0  # 17:06:35
ARRIVE = 1_798_280_702.0  # 18:25:02


def _slot(list_id=898, slot_id="52164", x=159, y=140, *, active=True, icon="3", raid_at=None):
    return {
        "list_id": list_id,
        "slot_id": str(slot_id),
        "x": x,
        "y": y,
        "distance": 17.0,
        "target_name": "",
        "troops": {"t4": 1, "t6": 1},
        "active": active,
        "running": 1,
        "icon": icon,
        "raid_at": None if raid_at is None else str(int(raid_at)),
    }


class TestT71OasisPostClearRed(unittest.TestCase):
    def setUp(self):
        self.mem = {
            "automations": {
                "farm_list": {
                    "enabled": True,
                    "rules": {},
                    "send_notes": {},
                    "last_sent": {},
                    "patrol": {"villages": {"18059": {"name": "07-1C", "tribe": 3}}},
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

    def test_post_clear_red_between_sent_and_arrive_breaks_grace_and_closes(self):
        """Regression for 159|140: red sword at 17:22:42 after 17:06:35 follow-up departed
        must NOT stay hidden behind grace 'waiting' until 18:25:02 arrival."""
        raid_1722 = SENT + 967.0  # 17:22:42
        now = raid_1722 + 30.0
        slot = _slot(icon="3", raid_at=raid_1722)
        state = rules.normalize_rules({"grace": {"898:159:140": {"sent_at": SENT, "arrive": ARRIVE}}})
        lists = {"898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059}}

        self.assertEqual(rules.grace_status(slot, state["grace"]["898:159:140"], now), "none")
        self.assertEqual(rules.oasis_row_action(slot, state, now), "clear")
        self.assertEqual(rules.oasis_bad_sword_keys({"898": [slot]}, lists, state, now), {"898:159:140"})

        self.mem["automations"]["farm_list"]["rules"] = state
        deactivated = []
        sent = []
        alerts = []

        class Page:
            def wait_for_timeout(self, ms):
                return None

        lane = fs.SendLane(clock=lambda: now)
        with (
            patch.object(fl, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(fl, "list_farm_lists", lambda page: [dict(lists["898"], village="07-1C")]),
            patch.object(patrol, "red_sword_slots", lambda page: [dict(slot)]),
            patch.object(fl, "deactivate_slot", lambda page, lid, sid: deactivated.append((lid, sid)) or "closed"),
            patch.object(fs, "send_rows", lambda page, lid, sids, **kw: sent.append((str(lid), sids)) or {"ok": True, "raids_sent": len(sids), "arrivals": []}),
        ):
            # The planner closes this detected red row; Start all only sends active rows.
            slot["active"] = False
            fs.send_round(Page(), lane, notify=alerts.append, clock=lambda: now)

        # Phase 2 single-owner: send lane never closes rows; check-lane planner owns closing and re-clearing.
        self.assertEqual(deactivated, [])
        self.assertEqual(sent, [])

    def test_pre_clear_and_near_departure_red_stay_waiting(self):
        lists = {"898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059}}
        state = rules.normalize_rules({"grace": {"898:159:140": {"sent_at": SENT, "arrive": ARRIVE}}})
        old_red = _slot(icon="3", raid_at=SENT - 300)
        skew_red = _slot(icon="3", raid_at=SENT + rules.GRACE_SLACK_SECONDS)
        now = SENT + 120.0
        self.assertEqual(rules.grace_status(old_red, state["grace"]["898:159:140"], now), "waiting")
        self.assertEqual(rules.grace_status(skew_red, state["grace"]["898:159:140"], now), "waiting")
        self.assertEqual(rules.oasis_bad_sword_keys({"898": [old_red]}, lists, state, now), set())
        self.assertEqual(rules.oasis_bad_sword_keys({"898": [skew_red]}, lists, state, now), set())

    def test_post_clear_green_before_arrive_keeps_waiting(self):
        slot = _slot(icon="1", raid_at=SENT + 967.0)
        state = rules.normalize_rules({"grace": {"898:159:140": {"sent_at": SENT, "arrive": ARRIVE}}})
        now = SENT + 1000.0
        self.assertEqual(rules.grace_status(slot, state["grace"]["898:159:140"], now), "waiting")
        self.assertEqual(rules.grace_wait_keys({"898": [slot]}, state, now), {"898:159:140"})

    def test_pending_grace_new_red_breaks_wait_but_old_red_stays_waiting(self):
        lists = {"898": {"id": "898", "name": "oasis-wood-crop", "village_id": 18059}}
        state = rules.normalize_rules({"grace": {"898:159:140": {"sent_at": SENT, "arrive": None, "pending": True}}})
        old_red = _slot(icon="3", raid_at=SENT - 60)
        new_red = _slot(icon="3", raid_at=SENT + rules.GRACE_SLACK_SECONDS + 30)
        now = SENT + rules.GRACE_SLACK_SECONDS + 60
        self.assertEqual(rules.grace_status(old_red, state["grace"]["898:159:140"], now), "waiting")
        self.assertEqual(rules.oasis_bad_sword_keys({"898": [old_red]}, lists, state, now), set())
        self.assertEqual(rules.grace_status(new_red, state["grace"]["898:159:140"], now), "none")
        self.assertEqual(rules.oasis_bad_sword_keys({"898": [new_red]}, lists, state, now), {"898:159:140"})

    def test_followup_red_at_arrive_still_triggers_close_red(self):
        slot = _slot(icon="3", raid_at=ARRIVE)
        state = rules.normalize_rules({"grace": {"898:159:140": {"sent_at": SENT, "arrive": ARRIVE}}})
        self.assertEqual(rules.grace_status(slot, state["grace"]["898:159:140"], ARRIVE + 16), "landed")
        self.assertEqual(rules.oasis_row_action(slot, state, ARRIVE + 16), "close_red")


class TestT71CatapultIngestBeforeObservation(unittest.TestCase):
    def test_early_catapult_ingest_runs_before_observation_scouts(self):
        src = inspect.getsource(dead_farm)
        idx_ingest = src.index("_pre_fetch_cata(")
        idx_expire = src.index("db.expire_past_eta_catapult_missions(server, now=ts)")
        idx_obs = src.index("run_observation_scouts(")
        self.assertLess(idx_ingest, idx_obs)
        self.assertLess(idx_expire, idx_obs)


if __name__ == "__main__":
    unittest.main()
