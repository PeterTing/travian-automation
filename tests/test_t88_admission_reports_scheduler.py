import copy
import queue
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from travian.config import SERVER
from travian import browser_scheduler as bs
from travian.modules import farm_disposition as fd
from travian.modules import target_admission as ta
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules import dead_farm_player_pause as pp

S = str(SERVER).rstrip("/")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "d.sqlite3"
        self.store = DeadFarmStore(self.db)
        pp.ensure_player_lock_schema(self.store)
        self.cfg = {"params": {"dead_farm": {"enabled": True}}}
        villages = [
            (101, 1, 1, 1, "Natars", None, None, 5),
            (102, 2, 2, 77, "friend", 19, "ASI", 1),
            (103, 3, 3, 507, "BDcat", 29, "KOALA", 6),
            (104, 4, 4, 508, "KoalaFree", 29, "KOALA", 6),
            (105, 5, 5, 600, "Dead", None, None, 1),
            (106, 6, 6, 601, "Excluded", 40, "BAD", 1),
            (17314, 0, 0, 1632, "Me", 19, "ASI", 1),
        ]
        with self.store._connect() as c:
            c.execute("INSERT INTO map_snapshots(server,snapshot_date,sha256,village_count,fetched_at) VALUES (?,?,?,?,?)",
                      (S, "2026-12-29", "x", len(villages), 1000))
            for vid, x, y, pid, pn, aid, an, tribe in villages:
                c.execute(
                    "INSERT INTO village_snapshots(server,snapshot_date,village_id,field_id,x,y,tribe_id,village_name,"
                    "player_id,player_name,alliance_id,alliance_name,population) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (S, "2026-12-29", vid, vid, x, y, tribe, f"v{vid}", pid, pn, aid, an, 100))
        pp.record_trigger_incidents(self.store, S, [{
            "incident_key": "p507:v103:sword", "village_id": 103, "x": 3, "y": 3,
            "player_id": 507, "player_name": "BDcat", "reason": "sword_loss", "evidence_at": 1000,
        }])
        self.patches = [
            mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", self.db),
            mock.patch("travian.store.load", side_effect=lambda: copy.deepcopy(self.cfg)),
        ]
        for p in self.patches:
            p.start()
        ta.invalidate()
        ta._slots.clear()
        ta._lists.clear()

    def tearDown(self):
        ta.invalidate()
        ta._slots.clear()
        ta._lists.clear()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def slot(self, sid, vid, active=True, running=0, lid=10):
        i = vid - 100
        return {"list_id": lid, "slot_id": sid, "target_id": vid, "x": i, "y": i,
                "target_name": f"village {vid}", "target_type": "0", "active": active,
                "running": running, "troops": {"t4": 5}}


class AdmissionTests(Base):
    def test_policy_decisions(self):
        self.cfg["params"]["dead_farm"]["excluded_alliances"] = "BAD"
        p = ta.load_policy(self.db, S, config=self.cfg)
        self.assertTrue(p.exclude_natars)
        for op in ("add", "move", "open", "keep"):
            self.assertEqual(p.decide(1, 1, operation=op).reason, "natars_excluded")
            self.assertEqual(p.decide(2, 2, operation=op).reason, "own_alliance_asi")
            self.assertEqual(p.decide(3, 3, operation=op).reason, "living_player_locked")
            self.assertTrue(p.decide(4, 4, operation=op).allowed)
            self.assertTrue(p.decide(5, 5, operation=op).allowed)
            self.assertEqual(p.decide(6, 6, operation=op).reason, "excluded_alliance")
        self.assertTrue(p.decide(2, 2, operation="catapult").blocked)
        self.assertEqual(p.decide(4, 4, operation="catapult").reason, "catapult_forbidden")
        self.assertTrue(p.decide(5, 5, operation="catapult").allowed)

        cfg = {"params": {"dead_farm": {"exclude_natars": False, "observe_locked_players": "507",
                                         "alliance_policies": {"40": {"raid": False}}}}}
        p2 = ta.load_policy(self.db, S, config=cfg)
        self.assertTrue(p2.decide(1, 1).allowed)
        self.assertEqual(p2.decide(3, 3).disposition, "observation")
        self.assertTrue(p2.decide(6, 6).blocked)

    def test_disposition_uses_policy_for_active_and_inactive_rows(self):
        lists = [{"id": 10, "name": "dead", "village_id": 17314, "village": "08"}]
        slots = [self.slot(1, 101), self.slot(2, 102, active=False), self.slot(3, 103),
                 self.slot(4, 104), self.slot(5, 105)]
        ctx = fd.load_context(self.db, S)
        got = {d["slot_id"]: (d["disposition"], d["reason"])
               for d in fd.classify_rows(lists, slots, {"10": "farm"}, {}, ctx, self.db, S)}
        self.assertEqual(got[1], ("delete", "natars_excluded"))
        self.assertEqual(got[2], ("delete", "own_alliance_asi"))
        self.assertEqual(got[3], ("delete", "living_player_locked"))
        self.assertNotIn(4, got)
        self.assertNotIn(5, got)

    def test_enforce_stops_active_rows_and_waits_for_inflight_waves(self):
        lists = [{"id": 10, "name": "dead", "village_id": 17314, "village": "08"},
                 {"id": 20, "name": "oasis-1", "village_id": 17314, "village": "08"}]
        oasis = {"list_id": 20, "slot_id": 9, "target_id": 999, "x": 50, "y": 50,
                 "target_type": "3", "is_oasis": True, "active": True, "running": 0}
        slots = [self.slot(1, 101), self.slot(2, 102, running=3), self.slot(3, 103, active=False),
                 self.slot(4, 104), oasis]
        calls = []
        with mock.patch.object(fd, "_ensure_off", side_effect=lambda pg, l, s: calls.append(("off", s)) or True), \
             mock.patch.object(fd, "_delete", side_effect=lambda pg, l, s: calls.append(("delete", s)) or True), \
             mock.patch.object(pp, "_default_sender", return_value=None):
            res = ta.enforce(object(), lists, slots, {"10": "farm", "20": "oasis"}, {})
        self.assertEqual(calls[:2], [("off", 2), ("off", 1)])  # ASI is stopped before other blocked rows
        self.assertIn(("delete", 1), calls)
        self.assertIn(("delete", 3), calls)
        self.assertNotIn(("delete", 2), calls)
        self.assertEqual(res["waiting"], 1)
        self.assertEqual([s["slot_id"] for s in slots], [2, 4, 9])
        self.assertFalse(slots[0]["active"])
        self.assertTrue(oasis["active"])

    def test_observation_choice_moves_locked_player(self):
        self.cfg["params"]["dead_farm"]["observe_locked_players"] = "507"
        lists = [{"id": 10, "name": "dead", "village_id": 17314, "village": "08"},
                 {"id": 11, "name": "觀察", "village_id": 17314, "village": "08"}]
        slots = [self.slot(3, 103)]
        with mock.patch.object(fd, "_ensure_off", return_value=True), \
             mock.patch.object(fd, "_add_row", return_value=True) as add, \
             mock.patch.object(fd, "_delete", return_value=True), \
             mock.patch.object(pp, "_default_sender", return_value=None):
            res = ta.enforce(object(), lists, slots, {}, {})
        add.assert_called_once()
        self.assertEqual(len(res["moved"]), 1)
        self.assertTrue(ta.write_decision(object(), 3, 3, operation="add", list_id=11).allowed)
        self.assertTrue(ta.write_decision(object(), 3, 3, operation="open", list_id=11).blocked)

    def test_write_gates_block_add_and_open(self):
        from travian.automations import dead_farm as df
        from travian.modules import farm_list as fl
        page = mock.Mock()
        ta.remember([{"id": 10, "name": "auto-dead-probe"}], [self.slot(1, 101, active=False)])
        self.assertFalse(fl.activate_slot(page, 10, 1))
        self.assertFalse(df._add_slot_to_managed_list_ui(
            page, 10, "auto-dead-probe", x=2, y=2, unit="t4", troops=2, active=True))
        self.assertFalse(fd._add_row(page, 10, 3, 3, {"t4": 2}))
        page.locator.assert_not_called()

    def test_green_report_does_not_release_locked_player(self):
        p = ta.load_policy(self.db, S, config=self.cfg)
        targets = [
            {"village_id": 103, "x": 3, "y": 3, "fail_reason": "raid_red_sword"},
            {"village_id": 105, "x": 5, "y": 5, "fail_reason": "raid_red_sword"},
            {"village_id": 101, "x": 1, "y": 1, "fail_reason": "raid_yellow_sword"},
        ]
        db = mock.Mock()
        released = p.sword_releases(db, S, targets, {}, {103: "green", 105: "green", 101: "green"}, {}, set(), 2000)
        self.assertEqual(released, ["5|5"])


class ReportCollectorTests(Base):
    def test_reports_deduplicated_by_report_id(self):
        from travian.automations import dead_farm as df
        from travian.modules.manual_farm_optimizer import ingest_manual_slot_raids
        lists = [{"id": 10, "name": "auto-dead-1-10", "village_id": 17314},
                 {"id": 12, "name": "dead", "village_id": 17314}]
        a = dict(self.slot(1, 105), raid_at="1800000000", last_raid_haul=100, icon="1",
                 raid_fields={"reportObjectId": "R1"})
        b = dict(self.slot(2, 105, lid=12), raid_at="1800000001", last_raid_haul=101, icon="1",
                 raid_fields={"reportObjectId": "R1"})
        n = df.ingest_managed_slot_last_raids(self.store, S, lists, [a, b], {})
        n += ingest_manual_slot_raids(None, self.store, S, lists, [a, b], fetch_zero_haul_overviews=False)
        self.assertEqual(n, 1)
        c = dict(self.slot(1, 105), raid_at="1800000600", last_raid_haul=100, icon="1",
                 raid_fields={"reportObjectId": "R2"})
        self.assertEqual(df.ingest_managed_slot_last_raids(self.store, S, lists, [c], {}), 1)
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("select count(*) from raid_history").fetchone()[0], 2)

    def test_collect_writes_raids_scouts_and_lockouts(self):
        from travian.modules import report_collector as rc
        from travian.store import load
        import tests
        lists = [{"id": 10, "name": "auto-dead-1-10", "village_id": 17314}]
        good = dict(self.slot(1, 105), raid_at=str(int(time.time())), last_raid_haul=100, icon="1",
                    raid_fields={"reportObjectId": "R10"})
        bad = dict(self.slot(2, 104), raid_at=str(int(time.time())), last_raid_haul=0, icon="3",
                   raid_fields={"reportObjectId": "R11"})

        def scouts(page, store, server, **kw):
            store.record_scout_report(server, 106, scout_type="defense", has_defenders=True, report_id="S1")
            return [{"report_id": "S1"}]

        cfg = copy.deepcopy(tests.MEMORY)
        cfg.setdefault("params", {}).setdefault("dead_farm", {}).update({"enabled": True, "catapult_enabled": False})
        with mock.patch.object(fd, "_read_lists", return_value=(lists, [good, bad])), \
             mock.patch("travian.automations.dead_farm.fetch_and_ingest_scout_reports", side_effect=scouts), \
             mock.patch("travian.modules.farm_owner_reports.observe_slot_report_owners", return_value={"stored": 0}):
            res = rc.collect(mock.Mock(), cfg)
            again = rc.collect(mock.Mock(), cfg)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["raids"], 2)
        self.assertEqual(res["scouts"], 1)
        self.assertEqual(again["raids"], 0)
        locks = pp.active_player_locks(self.store, S)
        self.assertIn(508, locks)
        self.assertIn(601, locks)


def load_bot():
    # Bind the testable scheduler consumer to the same test fakes.
    holder = types.SimpleNamespace(FUNCTIONS={})
    def consume(page, tasks, results, stopped):
        return bs.consume_persistent(
            page, tasks, results, stopped, functions=holder.FUNCTIONS,
            login_retry=lambda pg, action: action(), is_page_closed=lambda pg, err: False)
    holder.consume = consume
    return holder


class StopAt:
    def __init__(self, q):
        self.q = q
        self.stopped = threading.Event()

    def put(self, item):
        self.q.put(item)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "scheduler.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_survives_restart_and_is_fair(self):
        from travian.inflight import Inflight
        q = bs.PersistentFairQueue(self.path)
        q.put({"function": "farm_list", "params": {}, "inflight": "automation:farm_list"})
        q.put({"function": "dead_farm", "params": {}, "inflight": "automation:dead_farm"})
        first = q.get(timeout=0)
        self.assertEqual(first["function"], "farm_list")
        q.save_checkpoint(first["_scheduler_id"], {"farm_lists_done": ["1"]})
        q.put({"function": "report_collector", "params": {}, "inflight": "automation:report_collector"})

        restored = bs.PersistentFairQueue(self.path)
        inflight = Inflight()
        restored.restore_inflight(inflight)
        self.assertFalse(inflight.try_acquire("automation:farm_list"))
        order = [restored.get(timeout=0) for _ in range(3)]
        self.assertEqual([t["function"] for t in order], ["dead_farm", "report_collector", "farm_list"])
        self.assertEqual(order[-1]["_checkpoint"], {"farm_lists_done": ["1"]})
        with self.assertRaises(queue.Empty):
            restored.get(timeout=0)

    def test_long_task_pauses_and_resumes_between_other_tasks(self):
        bot = load_bot()
        q = bs.PersistentFairQueue(self.path)
        stopped = threading.Event()
        events = []

        def long_run(page, params):
            events.append("long-1")
            bs.mark_done("steps", "1")
            time.sleep(0.01)
            bs.checkpoint("long")
            events.append("long-2")
            return {"ok": True}

        def short_run(page, params):
            events.append("short")
            return {"ok": True}

        class Results(queue.Queue):
            def put(inner, item, *args, **kwargs):
                super(Results, inner).put(item, *args, **kwargs)
                if inner.qsize() == 2:
                    stopped.set()

        q.put({"function": "farm_list", "params": {}})
        q.put({"function": "report_collector", "params": {}})
        funcs = {"farm_list": types.SimpleNamespace(run=long_run),
                 "report_collector": types.SimpleNamespace(run=short_run)}
        results = Results()
        with mock.patch.object(bot, "FUNCTIONS", funcs), \
             mock.patch.dict(bs.CHUNK_SECONDS, {"farm_list": 0.0}):
            bot.consume(mock.Mock(), q, results, stopped)
        self.assertEqual(events, ["long-1", "short", "long-2"])
        with q._db() as c:
            self.assertEqual(c.execute("select count(*) from browser_tasks").fetchone()[0], 0)
            statuses = [r[0] for r in c.execute("select status from browser_runs order by id")]
        self.assertEqual(statuses, ["paused", "finished", "finished"])

    def test_restarted_task_sees_persisted_checkpoint(self):
        bot = load_bot()
        q = bs.PersistentFairQueue(self.path)
        stopped = threading.Event()
        q.put({"function": "farm_list", "params": {}})
        q.put({"function": "dead_farm", "params": {}})
        seen = []

        def first(page, params):
            bs.mark_done("farm_lists_done", "483")
            bs.checkpoint("farm")
            raise AssertionError("should not resume in first process")

        class StopQueue(bs.PersistentFairQueue):
            def get(inner, timeout=None):
                if getattr(inner, "count", 0) >= 1:
                    raise RuntimeError("simulated crash")
                inner.count = getattr(inner, "count", 0) + 1
                return super(StopQueue, inner).get(timeout=timeout)

        sq = StopQueue(self.path)
        with mock.patch.object(bot, "FUNCTIONS", {"farm_list": types.SimpleNamespace(run=first)}), \
             mock.patch.dict(bs.CHUNK_SECONDS, {"farm_list": 0.0}):
            with self.assertRaises(RuntimeError):
                bot.consume(mock.Mock(), sq, queue.Queue(), stopped)

        q2 = bs.PersistentFairQueue(self.path)

        def second(page, params):
            seen.append(bs.already_done("farm_lists_done", "483"))
            return {}

        class Results(queue.Queue):
            def put(inner, item, *args, **kwargs):
                super(Results, inner).put(item, *args, **kwargs)
                if inner.qsize() == 2:
                    stopped.set()

        funcs = {"farm_list": types.SimpleNamespace(run=second),
                 "dead_farm": types.SimpleNamespace(run=lambda p, x: {})}
        with mock.patch.object(bot, "FUNCTIONS", funcs):
            bot.consume(mock.Mock(), q2, Results(), stopped)
        self.assertEqual(seen, [True])


class AdmissionFairnessTests(Base):
    def test_slow_deactivation_does_not_prevent_deletion(self):
        lists = [{"id": 10, "name": "dead", "village_id": 17314, "village": "08"}]
        slots = [self.slot(1, 101), self.slot(2, 103, active=False), self.slot(3, 102, running=2)]
        deleted = []
        clock = [100.0]

        def off(pg, lid, sid):
            clock[0] += 300
            return True

        fake_time = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
        with mock.patch.object(ta, "time", fake_time), \
             mock.patch.object(fd, "_ensure_off", side_effect=off), \
             mock.patch.object(fd, "_delete", side_effect=lambda pg, l, s: deleted.append(s) or True), \
             mock.patch.object(pp, "_default_sender", return_value=None):
            res = ta.enforce(object(), lists, slots, {"10": "farm"}, {})
        self.assertEqual(sorted(deleted), [1, 2])
        self.assertEqual(res["waiting"], 1)
        self.assertEqual([x["slot_id"] for x in slots], [3])

    def test_every_ui_operation_yields_during_admission(self):
        from travian.modules import farm_list as fl
        path = Path(self.tmp.name) / "q.sqlite3"
        q = bs.PersistentFairQueue(path)
        stopped = threading.Event()
        events = []
        lists = [{"id": 10, "name": "dead", "village_id": 17314, "village": "08"}]
        slots = [self.slot(1, 101), self.slot(2, 105, active=False)]

        page = mock.Mock()

        @bs.ui_operation
        def inner(pg):
            events.append("inner")

        @bs.ui_operation
        def outer(pg):
            events.append("outer-start")
            inner(pg)
            events.append("outer-end")

        @bs.ui_operation
        def action(pg, lid, sid):
            outer(pg)
            return True

        def farm(pg, params):
            ta.enforce(pg, lists, slots, {"10": "farm"}, {})
            return {}

        def report(pg, params):
            events.append("report")
            return {}

        class Results(queue.Queue):
            def put(inner_self, item, *args, **kwargs):
                super().put(item, *args, **kwargs)
                if inner_self.qsize() == 2:
                    stopped.set()

        q.put({"function": "farm_list", "params": {}})
        q.put({"function": "report_collector", "params": {}})
        bot = load_bot()
        with mock.patch.object(bot, "FUNCTIONS", {"farm_list": types.SimpleNamespace(run=farm),
                                                  "report_collector": types.SimpleNamespace(run=report)}), \
             mock.patch.dict(bs.CHUNK_SECONDS, {"farm_list": 0.0}), \
             mock.patch.object(fd, "_ensure_off", action), \
             mock.patch.object(fd, "_delete", action), \
             mock.patch.object(fl, "open_farm_lists"), \
             mock.patch.object(pp, "_default_sender", return_value=None):
            bot.consume(page, q, Results(), stopped)
        self.assertIn("report", events)
        i = events.index("report")
        self.assertEqual(i % 3, 0, events)
        self.assertLess(i, len(events) - 1)
        self.assertEqual(slots[-1]["slot_id"], 2)
        self.assertEqual(len(slots), 1)
        self.assertTrue(getattr(fl.deactivate_slot, "__wrapped__", None))
        self.assertTrue(getattr(fl.activate_slot, "__wrapped__", None))
        self.assertTrue(getattr(fd._delete, "__wrapped__", None))
