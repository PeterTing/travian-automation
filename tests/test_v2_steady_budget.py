"""Peter 16:10: total troops, steady-state per-row commitment, clearing reserves."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from travian.v2.budget_loader import apply_v1_budget_data, load_v1_budget_data_ro
from travian.v2.invariants import check_plan_invariants
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, VillageState
from travian.v2.orchestrator import ClearingTask, V2Orchestrator
from travian.v2.rules import round_trip_hours, waves_in_flight

NOW = 1_800_000_000.0


def slot(x, dist, troops=None, vid=1, active=True):
    return SlotRecord(
        village_id=vid, list_id=10 + vid, list_name="oasis-wood", slot_id=x + 1000,
        x=x, y=1, xy=f"{x}|1", distance=dist, troops=dict(troops or {"t4": 10}),
        active=active, icon=1,
    )


def village(vid=1, total=None, **kw):
    kw.setdefault("tournament_level", 20)
    return VillageState(vid, f"V{vid}", 7, 0, 0, total_troops=dict(total or {"t4": 10000}), **kw)


def rows(plan, vid=1):
    return [r for pl in plan.villages[vid].lists for r in pl.rows]


def organize(vs, ss, **kw):
    meta = {s.xy: OasisMeta(s.xy, oasis_type="wood") for s in ss}
    return ListOrganizer(mode="baseline", **kw).organize(
        villages={v.village_id: v for v in vs}, slots=ss, targets={}, oasis_meta=meta, raid_stats={}
    )


class TestSteadyBudget(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"TRAVIAN_V2_SEND_INTERVAL_SECONDS": ""})
        p.start()
        self.addCleanup(p.stop)

    def test_artifact_and_per_village_tournament(self):
        # Hun t4 speed 16; 68 fields = 20 + 48.
        a = village(1, artifact_factor=2.0, tournament_level=20)
        b = village(2, artifact_factor=1.0, tournament_level=0)
        plan = organize([a, b], [slot(1, 68, vid=1), slot(1, 68, vid=2)])
        ra, rb = rows(plan, 1)[0], rows(plan, 2)[0]
        self.assertAlmostEqual(ra.rt_hours, 2 * (20 / 16 + 48 / (16 * 5.0)) / 2.0)
        self.assertAlmostEqual(rb.rt_hours, 2 * (68 / 16))
        self.assertEqual(ra.waves, math.ceil(ra.rt_hours * 3600 / 613))
        self.assertEqual(rb.waves, math.ceil(rb.rt_hours * 3600 / 613))
        self.assertLess(round_trip_hours(10, 7, {"t4": 1}, artifact=2, ts_level=0),
                        round_trip_hours(10, 7, {"t4": 1}, ts_level=0))

    def test_ceil_and_configurable_interval(self):
        self.assertEqual(waves_in_flight(570 / 3600, 570), 1)
        self.assertEqual(waves_in_flight(571 / 3600, 570), 2)
        self.assertEqual(waves_in_flight(1140 / 3600, 570), 2)
        v = village()
        s = slot(1, 68)
        default = rows(organize([v], [s]))[0]
        custom = rows(organize([v], [s], send_interval_seconds=1000))[0]
        self.assertEqual(ListOrganizer().send_interval_seconds, 613)
        self.assertEqual(default.waves, math.ceil(default.rt_hours * 3600 / 613))
        self.assertEqual(custom.waves, math.ceil(custom.rt_hours * 3600 / 1000))
        with mock.patch.dict(os.environ, {"TRAVIAN_V2_SEND_INTERVAL_SECONDS": "570"}):
            self.assertEqual(ListOrganizer().send_interval_seconds, 570)
        for bad in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                ListOrganizer(send_interval_seconds=bad)

    def test_old_parameters_undercommit_troops(self):
        # Old v2: fixed tournament multiplier 2.2, 660 s interval, no clearing reserve.
        dist, n = 120.0, 10
        old_rt = 2 * (20 / 16 + (dist - 20) / (16 * 2.2))
        old_commit = n * math.ceil(old_rt * 3600 / 660)
        # A village with a low Tournament Square, clearing troops in flight.
        v = village(total={"t4": old_commit}, tournament_level=2,
                    clearing_inflight={"t4": 20}, clearing_planned={"9|9": {"t4": 30}})
        plan = organize([v], [slot(1, dist)])
        r = rows(plan)[0]
        new_commit = n * r.waves
        self.assertLess(old_commit, new_commit)
        self.assertLessEqual(old_commit, v.total_troops["t4"])  # old plan would have opened it
        self.assertFalse(r.active)
        self.assertGreater(new_commit + v.clearing_reserve()["t4"], v.total_troops["t4"])

        # With artifact correction, the interval alone still makes 660 s commit less than 613 s.
        v2 = village(artifact_factor=2.0, tournament_level=20)
        new = rows(organize([v2], [slot(1, 100)]))[0]
        old_interval = rows(organize([v2], [slot(1, 100)], send_interval_seconds=660))[0]
        self.assertGreater(new.waves, old_interval.waves)

    def test_budget_uses_total_not_home_and_subtracts_clearing(self):
        v = village(home_troops={"t4": 0}, clearing_inflight={"t4": 40},
                    clearing_planned={"8|8": {"t4": 30}})
        probe = rows(organize([v], [slot(1, 30)]))[0]
        per = 10 * probe.waves
        v.total_troops = {"t4": per * 2 + 70}
        ss = [slot(1, 30), slot(2, 30), slot(3, 30)]
        plan = organize([v], ss)
        vp = plan.villages[1]
        self.assertEqual(sum(r.active for r in rows(plan)), 2)
        self.assertEqual(vp.clearing_reserve, {"t4": 70})
        self.assertEqual(vp.committed, {"t4": per * 2})
        for pl in vp.lists:
            self.assertEqual({r.active for r in pl.rows}, {pl.active})
        check = lambda: check_plan_invariants(plan, villages={1: v}, slots=ss, targets={}, raid_stats={})[2]
        self.assertEqual(check()["affordable_within_total_troops"], 0)
        v.home_troops = {"t4": 100000}
        v.clearing_inflight["t4"] += 1
        self.assertEqual(check()["affordable_within_total_troops"], 1)

    def test_orchestrator_queued_clearing_is_reserved(self):
        v = village()
        s = slot(1, 30)
        task = ClearingTask(village_id=1, xy="1|1", efficiency=1.0, queued_at=NOW, troops={"t4": 10000})
        o = V2Orchestrator(organizer=ListOrganizer(mode="baseline"), wall_clock=lambda: NOW)
        o.enqueue_clearing(task)
        rep = o.run_cycle(villages={1: v}, slots=[s], targets={},
                          oasis_meta={s.xy: OasisMeta(s.xy, oasis_type="wood")}, raid_stats={})
        self.assertEqual(rep.plan.villages[1].clearing_reserve, {"t4": 10000})
        self.assertFalse(rows(rep.plan)[0].active)
        self.assertEqual(v.clearing_planned, {})  # input state is not mutated

    def test_loader_reads_v1_data_and_flags_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir()
            rules = {
                "speed": {
                    "1": {"ts": 20, "ts_at": NOW - 60, "factor": 2.0004, "factor_at": NOW - 60},
                    "2": {"ts": 15, "ts_at": NOW - 7 * 3600, "factor": 1.5, "factor_at": NOW - 60},
                },
                "clear_queue": {
                    "11:1:1": {"list_id": "11"},
                    "11:2:1": {"list_id": "11", "units": {"t5": 7}},
                    "11:3:1": {"list_id": "11"},
                },
                "clearing_waves": {
                    "dup": {"village": "1", "row_key": "11:1:1", "units": {"t4": 50},
                            "sent_at": NOW - 100, "return_at": NOW + 1000},
                    "cfg": {"village": "1", "row_key": "11:4:1", "units": {"t6": 3},
                            "sent_at": NOW - 100, "return_at": NOW + 1000},
                },
            }
            (root / "bot_config.json").write_text(json.dumps({"automations": {"farm_list": {"rules": rules}}}))
            db = root / "data" / "troop_ledger.sqlite3"
            c = sqlite3.connect(db)
            c.execute("CREATE TABLE dispatches(village_id,row_key,kind,troops_json,sent_at,return_at)")
            c.execute("CREATE TABLE farm_list_sources(list_id,village_id,name)")
            c.executemany("INSERT INTO dispatches VALUES(?,?,?,?,?,?)", [
                (1, "11:1:1", "clear", json.dumps({"t4": 50}), NOW - 100, NOW + 1000),
                (1, "11:5:1", "clear", json.dumps({"t4": 999}), NOW - 3000, NOW - 1),
                (1, "11:6:1", "oasis", json.dumps({"t4": 888}), NOW - 100, NOW + 1000),
            ])
            c.commit()
            c.close()
            vs = {i: VillageState(i, str(i), 7, 0, 0, total_troops={"t4": 1000}) for i in (1, 2, 3)}
            load_v1_budget_data_ro(v1_data_dir=root / "data", villages=vs,
                                   slots=[slot(1, 30), slot(2, 30), slot(3, 30)], now=NOW)
            v = vs[1]
            self.assertEqual((v.artifact_factor, v.tournament_level), (2.0, 20))
            self.assertEqual(v.clearing_inflight, {"t4": 50, "t6": 3})  # no duplicate, no returned wave
            # The outbound wave to 1|1 already covers this queued entry.
            self.assertNotIn("1|1", v.clearing_planned)
            self.assertEqual(v.clearing_planned["2|1"], {"t5": 7})
            self.assertTrue(any("planned clearing 3|1" in x for x in v.budget_uncertainties))
            self.assertIsNone(vs[2].tournament_level)
            self.assertEqual(vs[2].artifact_factor, 1.5)
            self.assertTrue(any("stale" in x for x in vs[2].budget_uncertainties))
            self.assertIsNone(vs[3].tournament_level)
            self.assertTrue(any("unavailable" in x for x in vs[3].budget_uncertainties))
            plan = organize([vs[3]], [slot(1, 30, vid=3)])
            self.assertTrue(plan.villages[3].budget_uncertainties)
            self.assertEqual(v.clearing_planned["3|1"], {"t4": 999})
            self.assertEqual(v.clearing_planned_limit, 1)
            self.assertEqual(v.reserved_planned_clearing(), {"2|1": {"t5": 7}})
            self.assertEqual(v.steady_budget()["t4"], 950)


    def _load(self, queue, dispatches, active=True):
        v = village(total={"t4": 10000, "t5": 1000})
        ss = [slot(1, 30, active=active)]
        apply_v1_budget_data({1: v}, ss, rules={"clear_queue": queue},
                             clear_dispatches=dispatches, now=NOW)
        return v

    def test_queued_clearing_covered_by_inflight_wave_is_not_counted_twice(self):
        wave = {"village_id": 1, "row_key": "11:1:1", "troops_json": '{"t4": 100}',
                "sent_at": NOW - 100, "return_at": NOW + 900}
        # Entry was queued before dispatch: the in-flight wave fulfilled it.
        v = self._load({"11:1:1": {"list_id": "11", "queued_at": NOW - 500}}, [wave])
        self.assertEqual(v.clearing_planned, {})
        self.assertEqual(v.clearing_reserve(), {"t4": 100})
        self.assertEqual(v.steady_budget()["t4"], 9900)

        # A larger explicit wave needs only the additional troops.
        v = self._load({"11:1:1": {"list_id": "11", "queued_at": NOW - 50,
                                   "units": {"t4": 130}}}, [wave])
        self.assertEqual(v.clearing_reserve(), {"t4": 130})

        # New request after the earlier wave landed and returned needs its own reserve.
        returned = dict(wave, sent_at=NOW - 2000, return_at=NOW - 1000)
        v = self._load({"11:1:1": {"list_id": "11", "queued_at": NOW - 50}}, [returned])
        self.assertEqual(v.clearing_reserve(), {"t4": 100})
        self.assertEqual(v.clearing_planned, {"1|1": {"t4": 100}})

        # New request after landing but before returning is a separate wave.
        returning = dict(wave, sent_at=NOW - 900, return_at=NOW + 100)
        v = self._load({"11:1:1": {"list_id": "11", "queued_at": NOW - 50}}, [returning])
        self.assertEqual(v.clearing_reserve(), {"t4": 200})

    def test_planned_reserve_covers_one_cycle_not_entire_backlog(self):
        queue = {
            f"11:{x}:1": {"list_id": "11", "planned": True, "queued_at": NOW - 1000 + x,
                          "units": {"t4": 100}}
            for x in range(1, 38)
        }
        dispatches = [{
            "village_id": 1, "row_key": f"11:{100+i}:1", "troops_json": '{"t4": 40}',
            "sent_at": NOW - 50 - i * 300, "return_at": NOW + 3000,
        } for i in range(42)]
        v = self._load(queue, dispatches)
        # 42 waves / 4 hours * 613 s = about 1.79 -> 2 waves per cycle.
        self.assertEqual(len(v.clearing_planned), 37)
        self.assertEqual(list(v.reserved_planned_clearing()), ["1|1", "2|1"])
        self.assertEqual(v.clearing_inflight, {"t4": 1680})
        self.assertEqual(v.clearing_reserve(), {"t4": 1880})
        self.assertEqual(v.steady_budget()["t4"], 10000 - 1880)

        # The v2 orchestrator uses the same bound and does not re-add covered waves.
        tasks = [ClearingTask(village_id=1, xy=f"{x}|1", efficiency=float(100-x),
                              queued_at=NOW, troops={"t4": 100}) for x in (3, 4, 5)]
        tasks.append(ClearingTask(village_id=1, xy="100|1", efficiency=1000.0,
                                  queued_at=NOW, troops={"t4": 40}))
        o = V2Orchestrator(organizer=ListOrganizer(mode="baseline"), wall_clock=lambda: NOW)
        for t in tasks:
            o.enqueue_clearing(t)
        ss = [slot(20, 30)]
        rep = o.run_cycle(villages={1: v}, slots=ss, targets={},
                          oasis_meta={ss[0].xy: OasisMeta(ss[0].xy, oasis_type="wood")}, raid_stats={})
        self.assertEqual(rep.plan.villages[1].clearing_reserve, {"t4": 1880})

    def test_closed_oasis_awaiting_clearing_does_not_consume_budget(self):
        active = slot(1, 30, troops={"t4": 10}, active=True)
        waiting = slot(2, 30, troops={"t4": 10}, active=False)
        v = village()
        probe = rows(organize([v], [active]))[0]
        need = 10 * probe.waves
        dead = SlotRecord(village_id=1, list_id=50, list_name="dead", slot_id=99,
                          x=30, y=30, xy="30|30", distance=30, troops={"t4": 10},
                          active=True, icon=1)
        v.total_troops = {"t4": need * 2}
        plan = ListOrganizer(mode="baseline").organize(
            villages={1: v}, slots=[active, waiting, dead], targets={},
            oasis_meta={active.xy: OasisMeta(active.xy, oasis_type="wood"),
                        waiting.xy: OasisMeta(waiting.xy, oasis_type="wood")},
            raid_stats={})
        state = {r.xy: r for r in rows(plan)}
        self.assertFalse(state[waiting.xy].active)
        self.assertTrue(state[waiting.xy].needs_clearing)
        # The closed row itself is not a farm-list commitment. Its worst-case
        # clearing wave is reserved by v2, and that reserve can close other rows
        # when the village cannot afford both.
        waves = plan.villages[1].planned_clearing
        self.assertEqual([w.xy for w in waves], [waiting.xy])
        reserved = plan.villages[1].clearing_reserve.get("t4", 0)
        self.assertGreaterEqual(reserved, waves[0].troops.get("t4", 0))
        committed_waiting = state[waiting.xy].active
        self.assertFalse(committed_waiting)

if __name__ == "__main__":
    unittest.main()
