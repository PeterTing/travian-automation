from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.fake_game_page import FakeGamePage
from travian.v2.clearing_history import ClearingHistoryStore, remember_clearing
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, VillageState
from travian.v2.orchestrator import ClearingTask, V2Orchestrator
from travian.v2.preflight import exclude_live_send_lists
from travian.v2.sender import Sender
from travian.v2.write_gateway import WriteGateway


@dataclass
class CheckPage(FakeGamePage):
    villages: dict = field(default_factory=dict)
    owners: dict = field(default_factory=dict)
    sent_snapshots: list = field(default_factory=list)
    excluded: set = field(default_factory=set)

    def lid(self, name):
        return list(self.lists).index(name) + 1

    def fetch_live_farm_lists(self, *, refresh=True):
        out = []
        for name, rows in self.lists.items():
            for r in rows:
                x, y = map(int, r["xy"].split("|"))
                out.append(SlotRecord(
                    village_id=self.owners.get(name, 16572),
                    list_id=self.lid(name), list_name=name, slot_id=r["slot_id"],
                    x=x, y=y, xy=r["xy"], troops=dict(r["troops"]),
                    active=bool(r["active"]), haul=r.get("haul", 100),
                    is_oasis="oasis" in name,
                ))
        return out

    def fetch_live_villages(self):
        return self.villages

    @contextmanager
    def exclude_start_all_lists(self, excluded):
        self.excluded = set(excluded)
        try:
            yield
        finally:
            self.excluded = set()

    def press_start_all(self):
        self.start_all_presses += 1
        snapshot = []
        for name, rows in self.lists.items():
            if self.lid(name) in self.excluded:
                continue
            if self.owners.get(name) == 11607:
                continue
            for r in rows:
                if r["active"]:
                    snapshot.append((name, r["xy"], dict(r["troops"])))
        self.sent_snapshots.append(snapshot)
        return {"ok": True, "per_list": {}}


class TestPersistentClearing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "data" / "v2_clearing_history.sqlite3")
        troops = {f"t{i}": 2000 for i in range(1, 7)}
        self.v = VillageState(17314, "08", 7, 0, 0, dict(troops), dict(troops))
        self.now = 1_800_000_000.0
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)

    def make(self, persistent=True):
        return V2Orchestrator(
            organizer=ListOrganizer(), gateway=self.gw, shadow_mode=False,
            wall_clock=lambda: self.now,
            clearing_history_path=self.path if persistent else None,
        )

    def cycle(self, orch):
        return orch.run_cycle(villages={self.v.village_id: self.v}, slots=[], targets={},
                              oasis_meta={}, raid_stats={})

    def test_successful_clearing_survives_restart_and_drives_early_prediction(self):
        first = self.make()
        first.enqueue_clearing(ClearingTask(self.v.village_id, "5|5", 10.0, self.now, {"t6": 20}))
        self.cycle(first)
        self.assertEqual(len(self.page.clearings_sent), 1)
        expected = first._clearing_landings[(self.v.village_id, "5|5")]
        del first

        restarted = self.make()
        self.assertEqual(restarted._clearing_landings[(self.v.village_id, "5|5")], expected)
        rec = ClearingHistoryStore(self.path).load()[0]
        self.assertEqual(rec["sent_at"], self.now)
        self.assertEqual(rec["arrives_at"], expected)
        self.assertEqual(rec["troops"], {"t6": 20})

        self.now = expected + 5 * 3600
        self.cycle(restarted)
        row = SimpleNamespace(xy="5|5", distance=7.0, troops={"t4": 1, "t5": 1, "t6": 1},
                              clearing_in_flight=False, source_was_active=True, is_oasis=True)
        om = OasisMeta(xy="5|5", oasis_type="crop")
        with mock.patch("travian.v2.respawn_forecast.forecast_strong_respawn", return_value=True) as fc:
            self.assertTrue(restarted.organizer._predict_strong_respawn_before_arrival(self.v, row, om))
            self.assertEqual(fc.call_args.kwargs["elapsed_since_clear_s"], 5 * 3600)
            fc.reset_mock()
            fresh = self.make(persistent=False)
            self.cycle(fresh)
            self.assertFalse(fresh.organizer._predict_strong_respawn_before_arrival(self.v, row, om))
            fc.assert_not_called()

    def test_failed_clearing_is_not_recorded_and_latest_wave_replaces_previous(self):
        orch = self.make()
        with mock.patch.object(self.gw, "send_clearing", return_value=SimpleNamespace(ok=False)):
            orch.enqueue_clearing(ClearingTask(self.v.village_id, "5|5", 10.0, self.now, {"t6": 20}))
            self.cycle(orch)
        self.assertEqual(ClearingHistoryStore(self.path).load(), [])
        remember_clearing(orch._clearing_landings, 17314, "5|5", {"t6": 20}, self.now, self.now + 100)
        remember_clearing(orch._clearing_landings, 17314, "5|5", {"t6": 30}, self.now + 200, self.now + 300)
        self.assertEqual(self.make()._clearing_landings, {(17314, "5|5"): self.now + 300})
        self.assertEqual(ClearingHistoryStore(self.path).load()[0]["troops"], {"t6": 30})

    def test_live_runner_opens_persistent_store_in_data_directory(self):
        from travian.v2 import live_runner

        data = Path(self.tmp.name) / "live"
        port = mock.MagicMock()
        port._only_losses_cache_by_vid = {}
        port.fetch_live_farm_lists.return_value = []
        port.fetch_live_villages.return_value = {}
        report = SimpleNamespace(
            cycle_index=1, elapsed_s=0, budget_exceeded=False, villages_planned=0,
            total_diffs=0, writes_attempted=0, writes_ok=0, writes_failed=0,
            clearing_dispatched=0,
        )
        with mock.patch.object(live_runner, "GamePort", return_value=port),              mock.patch.object(live_runner, "_load_v1_intel_ro", return_value=({}, {}, {})),              mock.patch.object(live_runner, "load_v1_budget_data_ro"),              mock.patch.object(live_runner, "is_ceasefire_recovery_enabled", return_value=False),              mock.patch.dict("os.environ", {"TRAVIAN_V2_OASIS_CUTOVER_LEDGER": ""}),              mock.patch.object(V2Orchestrator, "run_cycle", return_value=report):
            state = {}
            live_runner.run_v2_orchestrator_cycle(object(), state=state, data_dir=data, notify=lambda *_: None)
            db = data / "v2_clearing_history.sqlite3"
            self.assertTrue(db.exists())
            remember_clearing(state["orchestrator"]._clearing_landings, 17314, "2|2",
                              {"t6": 10}, self.now, self.now + 60)
            state2 = {}
            live_runner.run_v2_orchestrator_cycle(object(), state=state2, data_dir=data, notify=lambda *_: None)
            self.assertEqual(state2["orchestrator"]._clearing_landings[(17314, "2|2")], self.now + 60)


class TestStartAllPreflight(unittest.TestCase):
    def setUp(self):
        self.page = CheckPage()
        total = {f"t{i}": 1000 for i in range(1, 7)}
        self.roman = VillageState(16572, "10-Roman-3C", 1, 0, 0, dict(total), dict(total))
        self.page.villages = {
            16572: self.roman,
            17314: VillageState(17314, "08", 7, 0, 0, dict(total), dict(total)),
            18818: VillageState(18818, "09-3C", 7, 0, 0, dict(total), dict(total)),
            18059: VillageState(18059, "07-1C", 3, 0, 0, dict(total), dict(total)),
            18256: VillageState(18256, "11-Teuton-2C", 2, 0, 0, dict(total), dict(total)),
            11607: VillageState(11607, "00-1C", 1, 0, 0, dict(total), dict(total)),
        }
        self.gw = WriteGateway(self.page)
        self.pf = self.gw.enable_preflight()
        self.sender = Sender(self.gw)

    def add(self, name, xy, troops, active=True, vid=16572, haul=100):
        self.page.seed_slot(name, xy, troops, active=active)
        self.page.lists[name][-1]["haul"] = haul
        self.page.owners[name] = vid

    def active(self, name):
        return [r["active"] for r in self.page.lists[name]]

    def test_clean_rows_send_without_writes_and_canonical_oases_are_preserved(self):
        self.add("v2-dead-a", "1|1", {"t3": 2, "t5": 1})
        self.add("v2-oasis-08", "2|2", {"t4": 1, "t5": 1, "t6": 1}, vid=17314)
        self.add("v2-oasis-09", "3|3", {"t4": 1, "t5": 1, "t6": 1}, vid=18818)
        self.add("v2-oasis-07", "4|4", {"t4": 1, "t6": 1}, vid=18059)
        self.add("v2-oasis-11", "5|5", {"t1": 2, "t6": 1}, vid=18256)
        self.add("v2-dead-closed", "6|6", {"t1": 1}, active=False)
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.pf.last_report.checked_rows, 5)
        self.assertEqual(self.pf.last_report.writes, 0)
        self.assertEqual(len(self.page.sent_snapshots[0]), 5)

    def test_low_attack_singleton_is_raised_before_sending(self):
        self.add("v2-dead-a", "1|1", {"t1": 1, "t3": 1, "t5": 1})
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.page.sent_snapshots, [[("v2-dead-a", "1|1", {"t1": 2, "t3": 2, "t5": 1})]])
        writes = [w for w in self.gw.audit_log if w.action == "edit_slot_troops"]
        self.assertEqual([(w.role, w.ok) for w in writes], [("ListOrganizer", True)])

    def test_invalid_oasis_and_mixed_lists_close_entirely_with_reason(self):
        self.add("v2-oasis-a", "1|1", {"t4": 2}, vid=17314)
        self.add("v2-oasis-a", "2|2", {"t4": 1, "t5": 1, "t6": 1}, vid=17314)
        self.add("v2-dead-mixed", "3|3", {"t5": 2})
        self.add("v2-dead-mixed", "4|4", {"t5": 2}, active=False)
        self.add("v2-dead-safe", "5|5", {"t5": 3})
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.active("v2-oasis-a"), [False, False])
        self.assertEqual(self.active("v2-dead-mixed"), [False, False])
        self.assertEqual([r[0] for r in self.page.sent_snapshots[0]], ["v2-dead-safe"])
        logs = [r.reason for r in self.gw.action_logger.records if r.action == "set_slot_active" and r.phase == "outcome"]
        self.assertTrue(any("preflight_oasis_composition" in r for r in logs))
        self.assertTrue(any("preflight_mixed_list" in r for r in logs))

    def test_shortage_closes_lowest_efficiency_whole_list(self):
        self.roman.home_troops["t5"] = 10
        self.add("v2-dead-low", "1|1", {"t5": 3}, haul=5)
        self.add("v2-dead-low", "2|2", {"t5": 3}, haul=5)
        self.add("v2-dead-high", "3|3", {"t5": 8}, haul=500)
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.active("v2-dead-low"), [False, False])
        self.assertEqual(self.active("v2-dead-high"), [True])
        self.assertEqual([r[0] for r in self.page.sent_snapshots[0]], ["v2-dead-high"])
        self.assertTrue(any(r.reason.startswith("preflight_troop_shortage") for r in self.gw.action_logger.records))

    def test_raising_floor_is_included_in_available_troop_check(self):
        self.roman.home_troops["t3"] = 3
        self.add("v2-dead-low", "1|1", {"t3": 1}, haul=1)
        self.add("v2-dead-high", "2|2", {"t3": 2}, haul=500)
        self.sender.press_once()
        self.assertEqual(self.active("v2-dead-low"), [False])
        self.assertEqual(self.active("v2-dead-high"), [True])

    def test_budget_excludes_deferred_lists_and_next_cycle_finishes_corrections(self):
        self.pf.max_writes = 1
        self.add("v2-oasis-bad", "1|1", {"t5": 1}, vid=17314)
        self.add("v2-oasis-bad", "2|2", {"t4": 1, "t5": 1, "t6": 1}, vid=17314)
        self.add("v2-dead-low", "3|3", {"t3": 1})
        self.add("v2-dead-safe", "4|4", {"t5": 2})
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.pf.last_report.writes, 1)
        self.assertEqual([r[0] for r in self.page.sent_snapshots[-1]], ["v2-dead-safe"])
        self.assertEqual(self.page.lists["v2-dead-low"][0]["troops"], {"t3": 1})
        self.assertEqual(self.page.excluded, set())

        self.pf.max_writes = 10
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.active("v2-oasis-bad"), [False, False])
        self.assertEqual(
            sorted((r[0], tuple(sorted(r[2].items()))) for r in self.page.sent_snapshots[-1]),
            [("v2-dead-low", (("t3", 2),)), ("v2-dead-safe", (("t5", 2),))],
        )

    def test_time_budget_stops_further_writes(self):
        ticks = [0.0]
        self.pf.clock = lambda: ticks[0]
        original = self.page.edit_slot_troops

        def slow(*args, **kwargs):
            ticks[0] += 100
            return original(*args, **kwargs)

        self.page.edit_slot_troops = slow
        self.add("v2-dead-a", "1|1", {"t3": 1})
        self.add("v2-dead-b", "2|2", {"t3": 1})
        self.assertTrue(self.sender.press_once().ok)
        self.assertEqual(self.pf.last_report.writes, 1)
        self.assertEqual(self.page.sent_snapshots[-1], [("v2-dead-a", "1|1", {"t3": 2})])

    def test_no_safe_rows_does_not_press_start_all(self):
        self.pf.max_writes = 0
        self.add("v2-dead-low", "1|1", {"t3": 1})
        ev = self.sender.press_once()
        self.assertFalse(ev.ok)
        self.assertEqual(ev.reason, "preflight_deferred_next_cycle")
        self.assertEqual(self.pf.last_report.writes, 0)
        self.assertEqual(self.page.start_all_presses, 0)

    def test_failed_write_excludes_list_for_this_cycle(self):
        self.page.fail_set_active_readback = True
        self.add("v2-dead-mixed", "1|1", {"t5": 2})
        self.add("v2-dead-mixed", "2|2", {"t5": 2}, active=False)
        self.add("v2-dead-safe", "3|3", {"t5": 2})
        self.sender.press_once()
        self.assertEqual([r[0] for r in self.page.sent_snapshots[-1]], ["v2-dead-safe"])

    def test_disabled_village_is_not_written_and_owned_discovery_uses_owner(self):
        self.add("v2-dead-disabled", "1|1", {"t3": 1}, vid=11607)
        self.add("待偵測-a", "2|2", {"t5": 2})
        self.add("待偵測-a", "3|3", {"t5": 2}, active=False)
        self.add("v2-dead-safe", "4|4", {"t5": 2})
        self.sender.press_once()
        self.assertEqual(self.page.lists["v2-dead-disabled"][0]["troops"], {"t3": 1})
        self.assertEqual(self.active("待偵測-a"), [False, False])
        roles = [w.role for w in self.gw.audit_log if w.action == "set_slot_active"]
        self.assertEqual(roles, ["DiscoveryScouter"])
        self.assertEqual(self.gw.refused_writes, [])

    def test_read_failure_never_sends(self):
        self.add("v2-dead-safe", "1|1", {"t5": 2})
        with mock.patch.object(self.page, "fetch_live_villages", side_effect=RuntimeError("read failed")):
            with self.assertRaises(RuntimeError):
                self.sender.press_once()
        self.assertEqual(self.page.start_all_presses, 0)


class TestLiveSelectiveStartAll(unittest.TestCase):
    def test_browser_filter_suppresses_excluded_and_unknown_requests(self):
        class Browser:
            def route(self, pattern, handler):
                self.handler = handler

            def unroute(self, pattern, handler):
                self.removed = True

        browser = Browser()

        def call(body):
            route = mock.MagicMock()
            route.request = SimpleNamespace(method="POST", post_data=json.dumps(body) if body is not None else "bad")
            browser.handler(route)
            return route

        with exclude_live_send_lists(browser, {2}) as stats:
            safe = call({"action": "farmList", "lists": [{"id": 1}]})
            safe.fallback.assert_called_once()
            blocked = call({"action": "farmList", "lists": [{"id": 2}]})
            blocked.fulfill.assert_called_once()
            blocked.fallback.assert_not_called()
            blocked.continue_.assert_not_called()
            mixed = call({"action": "farmList", "lists": [{"id": 1}, {"id": 2}]})
            sent = json.loads(mixed.continue_.call_args.kwargs["post_data"])
            self.assertEqual(sent["lists"], [{"id": 1}])
            unknown = call(None)
            unknown.fulfill.assert_called_once()
            unknown.fallback.assert_not_called()
        self.assertTrue(browser.removed)
        self.assertEqual(stats["suppressed"], ["2", "2"])

        with self.assertRaises(RuntimeError):
            browser.removed = False
            with exclude_live_send_lists(browser, {2}):
                raise RuntimeError("boom")
        self.assertTrue(browser.removed)


if __name__ == "__main__":
    unittest.main()
