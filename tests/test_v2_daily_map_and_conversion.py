import hashlib
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from email.utils import formatdate
from pathlib import Path
from unittest import mock

from travian.modules.dead_farm_map import DeadFarmStore, MapSqlFetchError
from travian.modules.map_schedule import TAIPEI, MapSyncScheduler, head_map_sql
from travian.sim.discovery_pipeline import simulate_map_discovery, simulate_observation
from travian.sim.game_port_adapter import SimGamePage
from travian.sim.world import SimFarmList, SimSlot, SimVillage, TravianSimWorld
from travian.v2 import unit_conversion as uc
from travian.v2.models import TargetRecord
from travian.v2.observation import ObservationTracker
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.list_organizer import ListOrganizer
from travian.v2.write_gateway import WriteGateway

SERVER = "https://rog.x1.asia.travian.com"


def ts(day=1, hour=8, minute=5, second=0):
    return datetime(2027, 1, day, hour, minute, second, tzinfo=TAIPEI).timestamp()


class TestDailyMapSchedule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = DeadFarmStore(self.base / "dead.sqlite3")
        self.version = 0
        self.headers_enabled = True
        self.heads = 0
        self.gets = 0
        self.modified = ts(1, 8, 0) - 86400
        self.fail = False

    def tearDown(self):
        self.tmp.cleanup()

    def headers(self):
        return {"last-modified": formatdate(self.modified, usegmt=True)} if self.headers_enabled else {}

    def head(self, server):
        self.heads += 1
        if self.fail:
            raise MapSqlFetchError("offline test failure")
        return self.headers()

    def download(self, server):
        self.gets += 1
        text = f"INSERT INTO `x_world` VALUES (100,5,5,1,20,'V',{30},'P',0,'',8,'',{100 + self.version})"
        return text, hashlib.sha256(text.encode()).hexdigest(), self.headers()

    def sync(self, now):
        return MapSyncScheduler(self.store, SERVER).sync(
            now, head=self.head, download=self.download, ingest=self.ingest
        )

    def ingest(self, date, text, digest):
        with self.store._connect() as c:
            if c.execute("SELECT 1 FROM map_snapshots WHERE server=? AND sha256=?", (SERVER, digest)).fetchone():
                return False
            c.execute(
                "INSERT INTO map_snapshots(server,snapshot_date,sha256,village_count,fetched_at) VALUES(?,?,?,?,?)",
                (SERVER, date, digest, 1, ts()),
            )
        return True

    def test_daily_head_skips_unchanged_and_learns_last_modified(self):
        self.assertEqual(self.sync(ts())["status"], "updated")
        self.assertEqual((self.heads, self.gets), (1, 1))
        self.assertEqual(self.sync(ts(1, 20))["status"], "skipped")
        self.assertEqual(self.sync(ts(2, 8, 4, 59))["status"], "skipped")
        self.assertEqual((self.heads, self.gets), (1, 1))

        first = self.sync(ts(2))
        self.assertEqual(first["status"], "unchanged")
        self.assertFalse(first["downloaded"])
        self.assertEqual(self.gets, 1)
        self.assertEqual(self.sync(ts(2, 8, 34, 59))["status"], "skipped")

        self.version = 1
        self.modified = ts(2, 8, 20)
        second = self.sync(ts(2, 8, 35))
        self.assertEqual(second["status"], "updated")
        state = MapSyncScheduler(self.store, SERVER)._read_all()[SERVER]
        self.assertEqual(state["history"][-1]["updated_at"], ts(2, 8, 20))
        self.assertEqual(state["history"][-1]["source"], "last_modified")
        self.assertEqual(state["estimated_update_seconds"], 8 * 3600 + 10 * 60)
        self.assertEqual(self.sync(ts(3, 8, 14))["status"], "skipped")
        self.version = 2
        self.modified = ts(3, 8, 20)
        self.assertEqual(self.sync(ts(3, 8, 15))["status"], "updated")

    def test_three_retries_then_wait_until_next_day(self):
        self.headers_enabled = False
        self.sync(ts())
        before = self.gets
        for minute in (5, 35, 65, 95):
            result = self.sync(ts(2, 8, 0) + minute * 60)
            self.assertEqual(result["status"], "unchanged")
        self.assertTrue(result["exhausted"])
        self.assertEqual(self.gets - before, 4)
        self.assertEqual(self.sync(ts(2, 12))["reason"], "exhausted")
        self.assertEqual(self.gets - before, 4)
        self.version = 1
        self.assertEqual(self.sync(ts(3))["status"], "updated")

    def test_errors_count_toward_retry_limit(self):
        self.fail = True
        for i in range(4):
            result = self.sync(ts(1, 8, 5) + i * 1800)
            self.assertEqual(result["status"], "error")
        self.assertEqual(self.sync(ts(1, 11))["reason"], "exhausted")
        self.assertEqual(self.heads, 4)

    def test_existing_daily_snapshot_is_not_downloaded_again(self):
        self.ingest("2027-01-01", "", "existing")
        self.assertEqual(self.sync(ts(1, 10))["reason"], "updated")
        self.assertEqual(self.heads, 0)

    def test_head_request_is_unauthenticated(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {"Last-Modified": formatdate(ts(), usegmt=True)}
        opener = mock.MagicMock()
        opener.open.return_value = response
        with mock.patch("travian.modules.map_schedule.urllib.request.build_opener", return_value=opener):
            result = head_map_sql(SERVER)
        req = opener.open.call_args.args[0]
        self.assertEqual(req.get_method(), "HEAD")
        self.assertNotIn("Cookie", req.headers)
        self.assertIn("last-modified", result)

    def test_default_simulations(self):
        sim = simulate_map_discovery(days=3)
        # Initial midnight catch-up plus one successful daily check per day.
        self.assertEqual(sim["head_requests"], 4)
        self.assertEqual(len(sim["updates"]), 4)
        delayed = simulate_map_discovery(days=1, server_delay_minutes=180)
        day = [c for c in delayed["checks"] if not c["at"].startswith("2027-01-01T00:00")]
        self.assertLessEqual(len(day), 4)

        reports = []
        for i in range(6):
            reports.append({"at": 1000 + i * 660, "xy": "1|1", "kind": "raid",
                            "source_vid": 1, "is_oasis": False, "haul": 10, "carry": 100})
            reports.append({"at": 1000 + i * 660, "xy": "2|2", "kind": "raid",
                            "source_vid": 1, "is_oasis": False, "haul": 100, "carry": 100})
        tracker = ObservationTracker()
        result = simulate_observation(reports, start=0, end=6 * 3600, tracker=tracker)
        self.assertEqual(result["early_graduation_hours"], 6)
        self.assertEqual(result["early_graduation_min_nonfull"], 6)
        self.assertTrue(tracker.entries["1|1"].classified)
        self.assertFalse(tracker.entries["2|2"].classified)
        self.assertTrue(tracker.is_ready_to_classify("2|2", 24 * 3600))

        gw = WriteGateway(page=SimGamePage(TravianSimWorld()))
        orch = V2Orchestrator(organizer=ListOrganizer(mode="same_unit"), gateway=gw, shadow_mode=True)
        self.assertEqual(orch.observation.early_graduation_seconds, 6 * 3600)


class TestUnitConversion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.record = self.data / "conversion.json"
        self.world = TravianSimWorld()
        troops = {"t1": 100, "t5": 100}
        self.world.add_village(SimVillage(1, "v", 1, 0, 0, home_troops=dict(troops), total_troops=dict(troops)))
        dead = SimFarmList(10, 1, "v2-dead")
        dead.slots[1] = SimSlot(1, 10, 1, "v2-dead", 5, 5, {"t1": 2}, active=True)
        self.world.farm_lists[10] = dead
        oasis = SimFarmList(11, 1, "v2-oasis")
        oasis.slots[2] = SimSlot(2, 11, 1, "v2-oasis", 6, 6, {"t1": 2}, active=True, is_oasis=True)
        self.world.farm_lists[11] = oasis
        self.port = SimGamePage(self.world)
        self.port.read_ownership_changes = lambda: []
        self.gw = WriteGateway(self.port)
        self.target = TargetRecord(xy="5|5", x=5, y=5, village_id=100, player_id=20)

    def tearDown(self):
        self.tmp.cleanup()

    def convert(self, **kw):
        args = dict(village_id=1, list_name="v2-dead", xy="5|5", unit="t5", count=2,
                    target=self.target, oasis_meta={}, record_path=self.record)
        args.update(kw)
        return uc.convert(self.port, self.gw, **args)

    def test_preview_convert_verify_and_rollback(self):
        self.assertEqual(self.convert()["status"], "preview")
        self.assertEqual(self.world.farm_lists[10].slots[1].troops, {"t1": 2})
        self.assertFalse(self.record.exists())

        with mock.patch.object(self.gw, "edit_slot_troops", wraps=self.gw.edit_slot_troops) as edit:
            result = self.convert(execute=True)
            self.assertEqual(edit.call_count, 1)
            self.assertEqual(edit.call_args.args[0], "ListOrganizer")
        self.assertEqual(result["status"], "converted")
        self.assertEqual(result["readback"], {"t5": 2})
        self.assertFalse(uc.verify(self.port, data_dir=self.data, record_path=self.record)["ok"])

        now = result["changed_at"] + 60
        slot = self.world.farm_lists[10].slots[1]
        event = {"ts_epoch": now, "phase": "outcome", "role": "Sender",
                 "action": "press_start_all", "result": "ok",
                 "readback": {"per_list": {"10": {"arrivals": {str(slot.slot_id): True}}}}}
        (self.data / "v2_actions.jsonl").write_text(json.dumps(event) + chr(10))
        self.assertFalse(uc.verify(self.port, data_dir=self.data, record_path=self.record)["ok"])
        with sqlite3.connect(self.data / "troop_ledger.sqlite3") as c:
            c.execute("CREATE TABLE dispatches(village_id INTEGER,row_key TEXT,troops_json TEXT,sent_at REAL,kind TEXT)")
            c.execute("INSERT INTO dispatches VALUES(1,'1:5:5','{\"t5\":2}',?,'raid')", (now,))
        self.assertTrue(uc.verify(self.port, data_dir=self.data, record_path=self.record)["ok"])

        preview = uc.rollback_rows(self.port, self.gw, record_path=self.record,
                                   target_loader=lambda xy: self.target, oasis_meta={})
        self.assertEqual(preview["rows"][0]["status"], "preview")
        self.assertEqual(self.world.farm_lists[10].slots[1].troops, {"t5": 2})
        rb = uc.rollback_rows(self.port, self.gw, record_path=self.record,
                              target_loader=lambda xy: self.target, oasis_meta={}, execute=True)
        self.assertTrue(rb["ok"])
        self.assertEqual(self.world.farm_lists[10].slots[1].troops, {"t1": 2})
        self.assertEqual(self.world.farm_lists[11].slots[2].troops, {"t1": 2})

    def test_rejects_unsafe_conversions(self):
        cases = [
            dict(list_name="v2-oasis", xy="6|6"),
            dict(target=TargetRecord(xy="5|5", x=5, y=5, alliance_name="ASI")),
            dict(unit="t2", count=1),
            dict(count=101),
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    self.convert(execute=True, **case)
        self.port.read_ownership_changes = lambda: [{"x": 5, "y": 5}]
        with self.assertRaises(ValueError):
            self.convert(execute=True)
        self.assertEqual(self.world.farm_lists[10].slots[1].troops, {"t1": 2})

    def test_full_snapshot_rollback_restores_pretest_unit(self):
        self.convert(execute=True)
        full = self.data / "full.json"
        uc.snapshot(self.port.fetch_live_farm_lists(), record_path=full,
                    target_loader=lambda xy: self.target, oasis_meta={}, single_record=self.record)
        saved = json.loads(full.read_text())
        self.assertEqual(len(saved["rows"]), 1)
        self.assertEqual(saved["rows"][0]["original"], {"t1": 2})
        result = uc.rollback_rows(self.port, self.gw, record_path=full,
                                  target_loader=lambda xy: self.target, oasis_meta={}, execute=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.world.farm_lists[10].slots[1].troops, {"t1": 2})
