"""Report-defender ownership detection for non-oasis farm-list rows (ASI conquest between snapshots)."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_owner_reports as fo


def _report(defender_html: str) -> str:
    return (
        '<div class="role attacker"><div class="header"><a href="/alliance/19">ASI</a> '
        '<a href="/profile/7">Ignatius</a></div><table></table></div>'
        f'<div class="role defender"><div class="header">{defender_html}</div><table><tbody></tbody></table></div>'
    )


class ParseDefenderTests(unittest.TestCase):
    def test_asi_conqueror(self):
        html = _report('<i class="tribeIcon bigTribe1"></i> 防禦者 [<a href="/alliance/19">ASI</a>] '
                       '<a href="/profile/498">aaron</a> 從村莊 <a href="/karte.php?x=-54&y=86">Natars -54|86</a>')
        d = fo.parse_report_defender(html)
        self.assertEqual(d["kind"], "player")
        self.assertEqual(d["player_id"], 498)
        self.assertEqual(d["player_name"], "aaron")
        self.assertEqual(d["alliance_id"], 19)
        self.assertEqual(d["alliance_name"], "ASI")

    def test_natars_and_nature(self):
        d = fo.parse_report_defender(_report('防禦者 <a href="/profile/1">Natars</a> 從村莊 Natars 37|87'))
        self.assertEqual(d["kind"], "natars")
        d = fo.parse_report_defender(_report("防禦者 自然界 從村莊 未被佔領的綠州"))
        self.assertEqual(d["kind"], "nature")

    def test_attacker_alliance_not_taken_as_defender(self):
        d = fo.parse_report_defender(_report('防禦者 <a href="/profile/4259">lionheart</a> 從村莊 lionheart的村莊'))
        self.assertEqual(d["player_id"], 4259)
        self.assertIsNone(d["alliance_id"])

    def test_no_defender_block(self):
        self.assertIsNone(fo.parse_report_defender("<html></html>"))


class _DB:
    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "db.sqlite3"
        con = sqlite3.connect(self.path)
        con.executescript(
            """
            CREATE TABLE map_snapshots (id INTEGER PRIMARY KEY, server TEXT, snapshot_date TEXT, sha256 TEXT,
                village_count INTEGER, fetched_at REAL);
            CREATE TABLE village_snapshots (server TEXT, snapshot_date TEXT, village_id INTEGER, field_id INTEGER,
                x INTEGER, y INTEGER, tribe_id INTEGER, village_name TEXT, player_id INTEGER, player_name TEXT,
                alliance_id INTEGER, alliance_name TEXT, population INTEGER);
            """
        )
        con.execute("INSERT INTO map_snapshots (server, snapshot_date, sha256, village_count, fetched_at) VALUES ('s','2026-12-22','a',1,1000)")
        con.execute("INSERT INTO village_snapshots VALUES ('s','2026-12-22',7535,1,-54,86,5,'Natars -54|86',1,'Natars',NULL,NULL,520)")
        con.commit()
        con.close()


class EffectiveOwnerTests(unittest.TestCase):
    def setUp(self):
        self.db = _DB()

    def _insert(self, rid, raid_at, pid, pname, aid, aname, kind="player"):
        with fo._conn(self.db.path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO farm_report_owners (server, report_id, village_id, x, y, raid_at, defender_kind,"
                " player_id, player_name, alliance_id, alliance_name, observed_at) VALUES ('s',?,?,?,?,?,?,?,?,?,?,?)",
                (rid, 7535, -54, 86, raid_at, kind, pid, pname, aid, aname, raid_at),
            )

    def test_report_newer_than_snapshot_overrides(self):
        self._insert("r1", 1500, 498, "aaron", 19, "ASI")
        o = fo.effective_owners(self.db.path, "s")[7535]
        self.assertEqual(o["owner_source"], "report")
        self.assertTrue(fo.owner_is_blocked(o, own_alliance_ids={19}))

    def test_report_older_than_snapshot_ignored(self):
        self._insert("r0", 900, 498, "aaron", 19, "ASI")
        o = fo.effective_owners(self.db.path, "s")[7535]
        self.assertEqual(o["owner_source"], "snapshot")
        self.assertFalse(fo.owner_is_blocked(o, own_alliance_ids={19}))

    def test_koala_not_blocked_but_excluded_blocked(self):
        koala = {"alliance_id": 29, "alliance_name": "KOALA", "player_id": 50, "player_name": "k"}
        self.assertFalse(fo.owner_is_blocked(koala, own_alliance_ids={19}))
        self.assertTrue(fo.owner_is_blocked(koala, own_alliance_ids={19}, excluded_alliances=["KOALA"]))
        self.assertTrue(fo.owner_is_blocked({"alliance_id": None, "alliance_name": "asi"}, own_alliance_ids=set()))


class EnforceTests(unittest.TestCase):
    def _slot(self, lid, sid, active, running, vid=7535):
        return {"list_id": lid, "slot_id": sid, "target_id": vid, "x": -54, "y": 86,
                "active": active, "running": running}

    def _run(self, slots, non_oasis, owners):
        calls = []
        import travian.modules.farm_list as fl
        import travian.automations.dead_farm as df
        orig = (fl.deactivate_slot, fl.open_farm_lists, df._delete_slot_ui)
        fl.deactivate_slot = lambda page, lid, sid: calls.append(("deactivate", lid, sid)) or "closed"
        fl.open_farm_lists = lambda page, fresh=False: None
        df._delete_slot_ui = lambda page, lid, sid, diag_log=None: calls.append(("delete", lid, sid)) or True
        try:
            res = fo.enforce_blocked_owner_rows(None, slots, non_oasis, {1: "dead", 2: "auto-dead-probe", 3: "oasis-1"},
                                                owners, own_alliance_ids={19})
        finally:
            fl.deactivate_slot, fl.open_farm_lists, df._delete_slot_ui = orig
        return res, calls

    def test_inflight_active_deactivated_then_deleted_when_landed(self):
        owners = {7535: {"alliance_id": 19, "alliance_name": "ASI", "player_name": "aaron", "owner_source": "report"}}
        res, calls = self._run([self._slot(1, 10, True, 5)], {1, 2}, owners)
        self.assertEqual(calls, [("deactivate", 1, 10)])
        res, calls = self._run([self._slot(1, 10, False, 5)], {1, 2}, owners)
        self.assertEqual(calls, [])
        self.assertEqual(res["waiting_inflight"], 1)
        res, calls = self._run([self._slot(2, 11, False, 0)], {1, 2}, owners)
        self.assertEqual(calls, [("delete", 2, 11)])

    def test_oasis_list_never_touched_and_unknown_running_not_deleted(self):
        owners = {7535: {"alliance_id": 19, "alliance_name": "ASI", "player_name": "aaron", "owner_source": "report"}}
        res, calls = self._run([self._slot(3, 12, True, 0)], {1, 2}, owners)
        self.assertEqual(calls, [])
        s = self._slot(1, 13, False, 0)
        s["running_known"] = False
        res, calls = self._run([s], {1, 2}, owners)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
