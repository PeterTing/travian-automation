import tempfile
from tests.admission_helpers import with_natars_allowed
import unittest
from pathlib import Path

from travian.modules import farm_disposition as fd
from travian.modules import farm_rules as rules

SERVER = "https://rog.x1.asia.travian.com"


def slot(lid, sid, x, y, *, active=False, name="Natars x|y", ttype="0", troops=None, haul=0, icon="1", target_id=None):
    return {
        "list_id": lid, "slot_id": sid, "x": x, "y": y, "active": active,
        "target_name": name, "target_type": ttype, "troops": troops or {"t4": 2},
        "last_raid_haul": haul, "icon": icon, "target_id": target_id or (1000 + sid),
        "running": 0, "distance": 10.0,
    }


def ctx(**kw):
    base = {
        "owners": {}, "locked": set(), "targets": {}, "koala_pids": set(),
        "own_aids": {19}, "own_pids": set(), "cata_inflight": set(), "zero_streak": {},
        "_owner_is_blocked": lambda owner, own_alliance_ids=(), own_player_ids=(): (
            owner.get("alliance_id") in set(own_alliance_ids) or owner.get("player_id") in set(own_player_ids)
        ),
    }
    base.update(kw)
    return base


class DispositionClassifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "d.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def classify(self, lists, slots, kinds, context, state=None):
        return fd.classify_rows(lists, slots, kinds, state or {}, context, self.db, SERVER)

    def test_living_player_and_asi_rows_are_deleted(self):
        lists = [{"id": 1, "name": "dead", "village_id": 10, "village": "08"}]
        slots = [
            slot(1, 1, -90, 68, name="Dorf von Housetime", ttype="1", target_id=501),
            slot(1, 2, -54, 86, name="aaron", ttype="1", target_id=502),
            slot(1, 3, 5, 5, name="Koala farm", ttype="1", target_id=503),
        ]
        c = ctx(
            owners={
                501: {"player_id": 129, "player_name": "Housetime", "alliance_id": 5},
                502: {"player_id": 77, "player_name": "aaron", "alliance_id": 19, "alliance_name": "ASI"},
                503: {"player_id": 88, "player_name": "koala", "alliance_id": 29, "alliance_name": "KOALA"},
            },
            locked={129, 88}, koala_pids={88},
        )
        got = {(d["slot_id"]): (d["disposition"], d["reason"]) for d in self.classify(lists, slots, {"1": "farm"}, c)}
        self.assertEqual(got[1], ("delete", "living_player_locked"))
        self.assertEqual(got[2], ("delete", "own_alliance_asi"))
        self.assertEqual(got.get(3), ("delete", "living_player_locked"))

    @with_natars_allowed
    def test_zero_haul_natars_go_to_observation_and_settler_placeholder_is_special(self):
        lists = [
            {"id": 1, "name": "dead", "village_id": 10, "village": "02"},
            {"id": 2, "name": "觀察", "village_id": 10, "village": "02"},
            {"id": 3, "name": "next target", "village_id": 11, "village": "08"},
        ]
        slots = [
            slot(1, 1, 65, 107, haul=0, target_id=601),
            slot(2, 2, 86, 111, haul=0, target_id=602),
            slot(3, 3, 173, -95, name="WiseScout`s village", ttype="1", troops={"t10": 1}, haul=None),
        ]
        c = ctx(targets={601: {"fail_reason": "zero_haul_cranny:1"}, 602: {"fail_reason": "zero_haul_cranny:1"}})
        got = {d["slot_id"]: (d["disposition"], d["reason"]) for d in self.classify(
            lists, slots, {"1": "farm", "2": "farm", "3": "farm"}, c)}
        self.assertEqual(got[1], ("observation", "zero_haul_observation"))
        self.assertEqual(got[2], ("observation", "zero_haul_observation"))
        self.assertEqual(got[3], ("special", "settler_placeholder"))

    @with_natars_allowed
    def test_observation_copy_with_later_haul_is_restored_to_original_list(self):
        lists = [
            {"id": 1, "name": "dead-h", "village_id": 10, "village": "02"},
            {"id": 2, "name": "觀察", "village_id": 10, "village": "02"},
            {"id": 3, "name": "觀察", "village_id": 11, "village": "08"},
        ]
        original = slot(1, 1, 47, 108, haul=195)
        original["running"] = 12
        zero = slot(1, 4, 23, 106, haul=0)
        slots = [original, slot(2, 2, 47, 108, haul=195), slot(1, 3, 60, 60, haul=50),
                 zero, slot(2, 5, 23, 106, haul=0)]
        got = {d["slot_id"]: (d["disposition"], d["reason"]) for d in self.classify(lists, slots, {"1": "farm"}, ctx())}
        # Latest wave brought loot: observation copy leaves observation, original back to normal logic.
        self.assertEqual(got[2], ("restore", "observation_restored_haul"))
        self.assertEqual(got[1], ("special", "green_awaiting_surplus_reopen"))
        # Still zero haul: the pending observation move continues.
        self.assertEqual(got[4], ("observation", "zero_haul_observation"))
        self.assertEqual(got[5], ("observation", "zero_haul_observation"))
        # A copy on another village's observation list does not count.
        self.assertNotEqual(got[3][0], "observation")

    @with_natars_allowed
    def test_every_inactive_row_gets_a_reason_and_reasons_are_saved(self):
        lists = [
            {"id": 1, "name": "dead", "village_id": 10, "village": "08"},
            {"id": 4, "name": "oasis-1", "village_id": 10, "village": "08"},
        ]
        slots = [
            slot(1, 1, 1, 1, haul=500, icon="3"),
            slot(1, 2, 2, 2, active=True),
            slot(4, 3, -138, 164, name="", ttype="3", troops={"t4": 1}, icon="3"),
            slot(4, 4, 9, 9, name="", ttype="2"),
        ]
        decisions = self.classify(lists, slots, {"1": "farm", "4": "oasis"}, ctx(),
                                  {"closed": {"4:-138:164": {"reason": "sword"}}})
        by = {d["slot_id"]: d for d in decisions}
        self.assertNotIn(2, by)
        self.assertEqual(by[1]["reason"], "sword_pending_clear")
        self.assertEqual(by[3]["reason"], "oasis_red_sword")
        self.assertEqual(by[4]["disposition"], "delete")
        self.assertTrue(all(d["reason"] in fd.REASON_LABELS for d in decisions))
        fd.save_reasons(self.db, SERVER, decisions, 1.0)
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            saved = dict(conn.execute("select slot_id, reason from farm_row_disposition").fetchall())
        self.assertEqual(saved, {1: "sword_pending_clear", 3: "oasis_red_sword", 4: "oasis_occupied_or_village"})


class PlanSkipsUnsendableRowsTests(unittest.TestCase):
    def test_front_rows_needing_missing_units_do_not_block_later_rows(self):
        # Live 00-1C oasis: front rows use t1 (village has 0) / t3 (village has 1), later rows t5 (369).
        rows = [
            {"list_id": 14, "x": -112, "y": 108, "order": 0, "active": False, "troops": {"t1": 3}, "distance": 7.3},
            {"list_id": 14, "x": -114, "y": 100, "order": 1, "active": False, "troops": {"t3": 2}, "distance": 7.8},
            {"list_id": 14, "x": -115, "y": 97, "order": 2, "active": False, "troops": {"t5": 2}, "distance": 9.8},
            {"list_id": 14, "x": -127, "y": 112, "order": 3, "active": False, "troops": {"t5": 2}, "distance": 10.0},
        ]
        plan = rules.plan_village(rows, 6, {"t3": 1, "t5": 369, "t6": 255})
        self.assertEqual([s["x"] for s in plan["open"]], [-115, -127])
        self.assertEqual(len(plan["skipped_unsendable"]), 2)

    def test_row_short_only_because_earlier_rows_used_troops_still_stops(self):
        rows = [
            {"list_id": 1, "x": i, "y": 0, "order": i, "active": False, "troops": {"t5": 2}, "distance": 1.0}
            for i in range(6)
        ]
        plan = rules.plan_village(rows, 7, {"t5": 5})
        opened = len(plan["open"])
        self.assertLess(opened, 6)
        self.assertEqual(plan["skipped_unsendable"], [])
        self.assertEqual([s["x"] for s in plan["open"]], list(range(opened)))


if __name__ == "__main__":
    unittest.main()
