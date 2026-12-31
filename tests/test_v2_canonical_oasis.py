"""Per-village canonical oasis compositions and one-time cutover normalization."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_game_page import FakeGamePage
from travian.v2.invariants import check_plan_invariants
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import SlotRecord, VillageState
from travian.v2.rules import round_trip_hours
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.write_gateway import OwnershipViolationError, RuleViolationError, WriteGateway

HUN = {"t4": 1, "t5": 1, "t6": 1}
GAUL = {"t4": 1, "t6": 1}
TEUTON = {"t1": 2, "t6": 1}


class TestCanonicalOasisCutover(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "cutover.json"
        total = {f"t{i}": 10000 for i in range(1, 7)}
        self.villages = {
            17314: VillageState(17314, "08", 7, 0, 0, dict(total)),
            18818: VillageState(18818, "09-3C", 7, 0, 0, dict(total)),
            18059: VillageState(18059, "07-1C", 3, 0, 0, dict(total)),
            18256: VillageState(18256, "11-Teuton-2C", 2, 0, 0, dict(total)),
            11607: VillageState(11607, "00-1C-1450", 6, 0, 0, dict(total)),
        }
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)
        self.organizer = ListOrganizer(mode="baseline", send_interval_seconds=613)

    def rows(self):
        data = [
            (17314, {"t5": 1}), (17314, {"t4": 2}), (17314, {"t4": 4}), (17314, HUN),
            (18818, {"t5": 1}), (18059, GAUL), (18256, TEUTON), (11607, {"t5": 2}),
        ]
        slots = []
        for i, (vid, troops) in enumerate(data, 1):
            name = f"mixed-{vid}"
            xy = f"{i}|1"
            sid = self.page.seed_slot(name, xy, dict(troops), active=True, slot_id=i)
            slots.append(SlotRecord(vid, vid, name, sid, i, 1, xy, distance=30,
                                    troops=dict(troops), active=True, icon=1, is_oasis=True))
        return slots

    def plan(self, slots):
        return self.organizer.organize(villages=self.villages, slots=slots, targets={},
                                       oasis_meta={}, raid_stats={})

    def check(self, plan, slots):
        return check_plan_invariants(plan, villages=self.villages, slots=slots, targets={},
                                     raid_stats={}, oasis_meta={})

    def orch(self, shadow=False):
        return V2Orchestrator(organizer=self.organizer, gateway=self.gw, shadow_mode=shadow)

    def cutover(self, slots, shadow=False, orch=None):
        return (orch or self.orch(shadow)).run_oasis_cutover(
            villages=self.villages, slots=slots, targets={}, oasis_meta={},
            ledger_path=str(self.ledger))

    def live(self, s):
        return self.page.read_slot_by_xy(s.list_name, s.xy)["troops"]

    def planned(self, plan, s):
        vp = plan.villages[s.village_id]
        return next(r for pl in vp.lists for r in pl.rows if r.xy == s.xy)

    def test_per_village_compositions_and_budget(self):
        slots = self.rows()
        for mode in ("baseline", "same_unit", "unit_aware"):
            self.organizer.mode = mode
            plan = self.plan(slots)
            for s in slots[:5]:
                self.assertEqual(self.planned(plan, s).troops, HUN)
            self.assertEqual(self.planned(plan, slots[5]).troops, GAUL)
            self.assertEqual(self.planned(plan, slots[6]).troops, TEUTON)
            self.assertEqual([n.xy for n in plan.oasis_normalizations], ["1|1", "2|1", "3|1", "5|1"])
            self.assertEqual(self.check(plan, slots)[0], [])
        teuton = self.planned(plan, slots[6])
        rt = round_trip_hours(30, 2, TEUTON, artifact=1.0, ts_level=None)
        waves = max(1, math.ceil(rt * 3600 / 613))
        self.assertEqual(teuton.waves, waves)
        self.assertEqual(plan.villages[18256].committed, {"t1": 2 * waves, "t6": waves})
        self.assertEqual(plan.disabled_oasis_report["11607"]["compositions"], {"t5=2": 1})
        self.assertNotIn(11607, plan.villages)

    def test_invariant_fires_for_each_village_noncanonical_composition(self):
        cases = [
            (17314, {"t5": 1}), (17314, {"t4": 2}), (17314, {"t4": 4}),
            (18818, GAUL),  # valid 11 shape, but not this village's composition
            (18059, HUN), (18256, {"t1": 1, "t6": 1}), (18256, HUN),
        ]
        for i, (vid, troops) in enumerate(cases, 1):
            with self.subTest(vid=vid, troops=troops):
                s = SlotRecord(vid, vid, f"mixed-{vid}", 100 + i, 100 + i, 1, f"{100+i}|1",
                               troops=dict(troops), active=True, icon=1, is_oasis=True)
                plan = self.plan([s])
                self.planned(plan, s).troops = dict(troops)
                plan.oasis_normalizations.clear()
                violations, _, counts = self.check(plan, [s])
                self.assertEqual(counts["oasis_troops_canonical"], 1)
                self.assertTrue(any(v.startswith("[oasis_troops_canonical]") for v in violations))

                # A canonical row changed into another, also canonical-looking composition.
                s.troops = dict({17314: HUN, 18818: HUN, 18059: GAUL, 18256: TEUTON}[vid])
                plan = self.plan([s])
                self.planned(plan, s).troops = dict(troops)
                _, _, counts = self.check(plan, [s])
                self.assertEqual(counts["oasis_troops_canonical"], 1)
                self.assertEqual(counts["oasis_troops_unchanged"], 1)

    def test_invariant_fires_on_unrecorded_or_forged_normalization(self):
        slots = self.rows()
        plan = self.plan(slots)
        plan.oasis_normalizations.pop(0)
        _, _, counts = self.check(plan, slots)
        self.assertEqual(counts["oasis_troops_unchanged"], 1)

        plan = self.plan(slots)
        plan.oasis_normalizations[0].after = {"t4": 4}
        _, _, counts = self.check(plan, slots)
        self.assertGreaterEqual(counts["oasis_troops_unchanged"], 1)

        plan = self.plan(slots)
        forged = plan.oasis_normalizations[0]
        s = slots[5]
        forged.village_id, forged.list_id, forged.list_name = s.village_id, s.list_id, s.list_name
        forged.slot_id, forged.xy, forged.before, forged.after = s.slot_id, s.xy, dict(GAUL), dict(GAUL)
        _, _, counts = self.check(plan, slots)
        self.assertGreaterEqual(counts["oasis_troops_unchanged"], 1)

        # Excluded non-canonical rows without a planned normalization still fail.
        plan = self.plan(slots)
        excluded = slots[0]
        vp = plan.villages[excluded.village_id]
        for pl in vp.lists:
            pl.rows = [r for r in pl.rows if r.xy != excluded.xy]
        plan.oasis_normalizations = [n for n in plan.oasis_normalizations if n.xy != excluded.xy]
        _, _, counts = self.check(plan, slots)
        self.assertEqual(counts["oasis_troops_canonical"], 1)

    def test_shadow_and_regular_cycles_do_not_write(self):
        slots = self.rows()
        with mock.patch.object(self.page, "edit_slot_troops", wraps=self.page.edit_slot_troops) as write:
            shadow = self.orch(shadow=True)
            rep = shadow.run_cycle(villages=self.villages, slots=slots, targets={},
                                   oasis_meta={}, raid_stats={})
            self.assertEqual(len(rep.plan.oasis_normalizations), 4)
            result = self.cutover(slots, orch=shadow)
            self.assertEqual(result["status"], "planned")
            self.assertEqual(len(result["planned"]), 4)

            live = self.orch(shadow=False)
            live.run_cycle(villages=self.villages, slots=slots, targets={}, oasis_meta={}, raid_stats={})

            self.page.shadow_mode = True
            result = self.cutover(slots, orch=live)
            self.assertEqual(result["status"], "planned")
            result = self.gw.cutover_normalize_oases(
                "ListOrganizer", villages=self.villages, slots=slots, targets={},
                ledger_path=self.ledger, shadow=False)
            self.assertEqual(result["status"], "planned")
            write.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_cutover_normalizes_once_and_verifies(self):
        slots = self.rows()
        result = self.cutover(slots)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(result["verified"]), 4)
        for s in slots[:5]:
            self.assertEqual(self.live(s), HUN)
        self.assertEqual(self.live(slots[5]), GAUL)
        self.assertEqual(self.live(slots[6]), TEUTON)
        self.assertEqual(self.live(slots[7]), {"t5": 2})
        ledger = json.loads(self.ledger.read_text())
        self.assertEqual(ledger["status"], "completed")
        self.assertEqual({r["status"] for r in ledger["rows"].values()}, {"verified"})
        outcomes = [r for r in self.gw.action_logger.records
                    if r.intent == "normalize_oasis_troops" and r.phase == "outcome"]
        self.assertEqual(len(outcomes), 4)
        self.assertTrue(all(r.result == "ok" and r.readback["verified"] for r in outcomes))

        # Restarting the gateway does not allow a second cutover.
        self.gw = WriteGateway(self.page)
        with self.assertRaisesRegex(RuleViolationError, "already been performed"):
            self.cutover(slots)

    def test_all_other_oasis_troop_writes_are_refused(self):
        slots = self.rows()
        for rows in self.page.lists.values():
            for row in rows:
                row["is_oasis"] = True
        original = self.page.read_slot_by_xy

        def read_with_metadata(list_name, xy):
            row = original(list_name, xy)
            if row is not None:
                row["is_oasis"] = True
            return row

        self.page.read_slot_by_xy = read_with_metadata
        for s, target in [
            (slots[0], HUN),                 # even normalization needs cutover
            (slots[3], {"t4": 2}),           # changing a canonical row
            (slots[5], HUN),
            (slots[6], {"t1": 1, "t6": 1}),
        ]:
            with self.subTest(xy=s.xy):
                with self.assertRaisesRegex(RuleViolationError, "oasis row"):
                    self.gw.edit_slot_troops("ListOrganizer", list_name=s.list_name, xy=s.xy,
                                             troops=target, village=self.villages[s.village_id])
                self.assertEqual(self.live(s), s.troops)

        n = self.plan(slots).oasis_normalizations[0]
        with self.assertRaisesRegex(RuleViolationError, "only_at_cutover"):
            self.gw._normalize_oasis_row("ListOrganizer", n, self.villages[n.village_id], None,
                                         ledger={"rows": {}}, save=lambda: None)
        with self.assertRaises(OwnershipViolationError):
            self.gw.cutover_normalize_oases(
                "DiscoveryScouter", villages=self.villages, slots=slots, targets={},
                ledger_path=self.ledger, shadow=False)
        with self.assertRaisesRegex(RuleViolationError, "ledger"):
            self.gw.cutover_normalize_oases(
                "ListOrganizer", villages=self.villages, slots=slots, targets={}, shadow=False)

    def test_cutover_refuses_row_changed_since_planning(self):
        slots = self.rows()
        self.page.lists[slots[0].list_name][0]["troops"] = dict(HUN)
        with self.assertRaisesRegex(RuleViolationError, "already_canonical"):
            self.cutover(slots)
        self.assertEqual(self.live(slots[1]), {"t4": 2})

    def test_cutover_refuses_wrong_village(self):
        slots = self.rows()
        original = self.page.read_slot_by_xy

        def wrong(list_name, xy):
            row = original(list_name, xy)
            if row:
                row["village_id"] = 999
            return row

        with mock.patch.object(self.page, "read_slot_by_xy", side_effect=wrong):
            with self.assertRaisesRegex(RuleViolationError, "slot_identity_changed"):
                self.cutover(slots)
        self.assertEqual(self.live(slots[0]), {"t5": 1})

    def test_readback_mismatch_fails_and_stops_cutover(self):
        slots = self.rows()
        self.page.reject_unit_type_change = True
        result = self.cutover(slots)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["verified"], [])
        self.assertEqual(json.loads(self.ledger.read_text())["status"], "failed")
        self.assertEqual(self.live(slots[2]), {"t4": 4})
        self.assertTrue(any(r.result_kind == "mismatch" for r in self.gw.audit_log))

    def test_new_oasis_rows_must_match_village(self):
        self.gw.add_slot("ListOrganizer", village=self.villages[18059], list_name="v2-oasis-other-1",
                         xy="40|1", troops=dict(GAUL))
        self.gw.add_slot("ListOrganizer", village=self.villages[18256], list_name="v2-oasis-other-1",
                         xy="41|1", troops=dict(TEUTON))
        with self.assertRaisesRegex(RuleViolationError, "canonical"):
            self.gw.add_slot("ListOrganizer", village=self.villages[18059],
                             list_name="v2-oasis-other-1", xy="42|1", troops={"t2": 1, "t4": 1, "t6": 1})


    def test_after_cutover_deviation_is_reported_and_not_replanned(self):
        import os
        slots = self.rows()
        with mock.patch.dict(os.environ, {"TRAVIAN_V2_OASIS_CUTOVER_LEDGER": str(self.ledger)}):
            self.assertEqual(self.cutover(slots)["status"], "completed")
            # Stale/deviating live row after cutover must be reported, never normalized again.
            plan = self.plan([slots[0]])
            self.assertEqual(plan.oasis_normalizations, [])
            self.assertEqual(self.planned(plan, slots[0]).troops, slots[0].troops)
            _, _, counts = self.check(plan, [slots[0]])
            self.assertEqual(counts["oasis_troops_canonical"], 1)
            with self.assertRaisesRegex(RuleViolationError, "already been performed"):
                self.cutover(slots)

    def test_move_reports_oasis_troop_change(self):
        s = self.rows()[0]
        original = self.page.move_slot

        def bad_move(src, sid, dst):
            ok = original(src, sid, dst)
            self.page.lists[dst][0]["troops"] = dict(HUN)
            return ok

        slots_row = self.page.read_slot_by_xy
        def read(name, xy):
            row = slots_row(name, xy)
            if row:
                row["is_oasis"] = True
            return row
        with mock.patch.object(self.page, "move_slot", side_effect=bad_move), \
             mock.patch.object(self.page, "read_slot_by_xy", side_effect=read):
            res = self.gw.atomic_move_slot("ListOrganizer", src_list=s.list_name,
                                           dst_list="oasis-destination", xy=s.xy,
                                           village=self.villages[s.village_id])
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "oasis_troops_changed_during_move")


if __name__ == "__main__":
    unittest.main()
