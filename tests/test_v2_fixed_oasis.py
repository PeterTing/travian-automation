"""Peter 2026-12-31 17:29: per-village canonical oasis troops."""
from __future__ import annotations

import math
import os
import unittest
from unittest import mock

from travian.v2.invariants import check_plan_invariants
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import DiffOp, OasisMeta, SlotRecord, VillageState
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.rules import is_canonical_oasis, round_trip_hours, slot_target_is_oasis

FIXED = {"t4": 1, "t5": 1, "t6": 1}


def oasis(x, troops=None, *, active=True, icon=1, name="oasis-wood", is_oasis=False):
    return SlotRecord(village_id=1, list_id=11, list_name=name, slot_id=x, x=x, y=1,
                      xy=f"{x}|1", distance=100, troops=dict(FIXED if troops is None else troops),
                      active=active, icon=icon, is_oasis=is_oasis)


class TestFixedOasis(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"TRAVIAN_V2_SEND_INTERVAL_SECONDS": ""})
        p.start()
        self.addCleanup(p.stop)
        self.v = VillageState(1, "09-3C", 7, 0, 0,
                              total_troops={"t4": 10000, "t5": 10000, "t6": 10000},
                              artifact_factor=2.0, tournament_level=20)

    def plan(self, slots, mode="baseline"):
        meta = {s.xy: OasisMeta(s.xy, oasis_type="wood") for s in slots if not s.list_name.startswith("dead")}
        plan = ListOrganizer(mode=mode).organize(villages={1: self.v}, slots=slots, targets={},
                                                 oasis_meta=meta, raid_stats={})
        return plan, meta

    def check(self, plan, slots, meta):
        return check_plan_invariants(plan, villages={1: self.v}, slots=slots, targets={},
                                     raid_stats={}, oasis_meta=meta)

    def all_rows(self, plan):
        vp = plan.villages[1]
        return {r.xy: r for r in [r for pl in vp.lists for r in pl.rows]
                + vp.quarantine_red + vp.quarantine_yellow}

    def test_no_mode_changes_oasis_troops(self):
        for mode in ("baseline", "same_unit", "unit_aware"):
            with self.subTest(mode=mode):
                slots = [
                    oasis(1),
                    oasis(2, {"t5": 1}),
                    oasis(3, {"t4": 4}, active=False),
                    oasis(4, {"t4": 2}, icon=3),
                    oasis(5, {}),
                ]
                plan, meta = self.plan(slots, mode)
                got = self.all_rows(plan)
                for s in slots:
                    self.assertEqual(got[s.xy].troops, FIXED)
                    self.assertEqual(got[s.xy].orig_troops, s.troops)
                self.assertFalse([d for d in plan.villages[1].diffs if d.op == "edit_troops"])
                self.assertEqual([n.xy for n in plan.oasis_normalizations], ["2|1", "3|1", "4|1", "5|1"])
                _, _, counts = self.check(plan, slots, meta)
                self.assertEqual(counts["oasis_troops_unchanged"], 0)
                self.assertEqual(counts["oasis_troops_canonical"], 0)

    def test_budget_commits_fixed_111_times_waves(self):
        s = oasis(1)
        plan, meta = self.plan([s])
        rt = round_trip_hours(100, 7, FIXED, artifact=2.0, ts_level=20)
        waves = math.ceil(rt * 3600 / 613)
        self.assertEqual(plan.villages[1].committed, {u: waves for u in FIXED})
        self.assertEqual(self.check(plan, [s], meta)[0], [])

        # One troop short in t6: the whole row stays closed; troops are not reduced.
        self.v.total_troops["t6"] = waves - 1
        plan, meta = self.plan([s])
        row = self.all_rows(plan)[s.xy]
        self.assertFalse(row.active)
        self.assertEqual(row.troops, FIXED)

    def test_invariant_fires_on_planned_oasis_change(self):
        s = oasis(1)
        plan, meta = self.plan([s])
        self.all_rows(plan)[s.xy].troops = {"t2": 1, "t4": 1, "t5": 1}
        violations, _, counts = self.check(plan, [s], meta)
        self.assertEqual(counts["oasis_troops_unchanged"], 1)
        self.assertTrue(any(v.startswith("[oasis_troops_unchanged]") for v in violations))

    def test_invariant_fires_on_non_111_oasis(self):
        for troops in ({"t4": 2}, {"t5": 1}, {"t4": 4}, {"t4": 1, "t6": 1},
                       {"t4": 2, "t5": 1, "t6": 1}, {"t3": 1, "t4": 1, "t5": 1, "t6": 1}):
            with self.subTest(troops=troops):
                s = oasis(1, troops)
                plan, meta = self.plan([s])
                # A plan that retains the non-canonical live composition must fail.
                self.all_rows(plan)[s.xy].troops = dict(troops)
                plan.oasis_normalizations.clear()
                violations, _, counts = self.check(plan, [s], meta)
                self.assertEqual(counts["oasis_troops_canonical"], 1)
                self.assertEqual(counts["oasis_troops_unchanged"], 0)
                self.assertTrue(any(v.startswith("[oasis_troops_canonical]") for v in violations))

    def test_invariant_detects_hidden_change_and_edit_diff(self):
        s = oasis(1)
        plan, meta = self.plan([s])
        r = self.all_rows(plan)[s.xy]
        r.is_oasis = False
        r.troops = {"t4": 2, "t5": 1, "t6": 1}
        r.orig_troops = dict(r.troops)
        plan.villages[1].diffs.append(
            DiffOp(op="edit_troops", village_id=1, xy=s.xy, target_list="v2-oasis-other-1",
                   troops=dict(r.troops))
        )
        _, _, counts = self.check(plan, [s], meta)
        self.assertEqual(counts["oasis_troops_unchanged"], 2)
        self.assertEqual(counts["oasis_troops_canonical"], 1)

    def test_explicit_oasis_type_protects_unusually_named_list(self):
        self.assertTrue(slot_target_is_oasis({"target": {"type": 3}}))
        self.assertFalse(slot_target_is_oasis({"target": {"type": 1}}))
        s = oasis(1, name="wood-crop", is_oasis=True, troops={"t5": 1})
        self.v.tribe = 3  # Gaul t5 is below attack 60
        plan = ListOrganizer(mode="same_unit").organize(
            villages={1: self.v}, slots=[s], targets={}, oasis_meta={}, raid_stats={})
        r = self.all_rows(plan)[s.xy]
        self.assertTrue(r.is_oasis)
        self.assertEqual(r.troops, FIXED)
        self.assertEqual(len(plan.oasis_normalizations), 1)
        _, _, counts = self.check(plan, [s], {})
        self.assertEqual(counts["oasis_troops_canonical"], 0)
        r.troops = {"t5": 1}
        _, _, counts = self.check(plan, [s], {})
        self.assertEqual(counts["oasis_troops_canonical"], 1)
        self.assertEqual(counts["min_troop_floor"], 1)

    def test_orchestrator_never_writes_oasis_troop_edit(self):
        s = oasis(1)
        plan, meta = self.plan([s])
        plan.villages[1].diffs.append(
            DiffOp(op="edit_troops", village_id=1, xy=s.xy, target_list="wood-crop",
                   troops={"t4": 5}))
        organizer = mock.Mock()
        organizer.organize.return_value = plan
        gateway = mock.Mock()
        o = V2Orchestrator(organizer=organizer, gateway=gateway, shadow_mode=False)
        o.run_cycle(villages={1: self.v}, slots=[s], targets={}, oasis_meta={}, raid_stats={})
        gateway.edit_slot_troops.assert_not_called()

    def test_canonical_definition(self):
        self.assertTrue(is_canonical_oasis({"t4": 1, "t5": 1, "t6": 1, "t1": 0}, 18818))
        self.assertFalse(is_canonical_oasis({}, 18818))


    def test_gateway_refuses_oasis_troop_edit(self):
        from tests.fake_game_page import FakeGamePage
        from travian.v2.write_gateway import RuleViolationError, WriteGateway

        page = FakeGamePage()
        gw = WriteGateway(page)
        page.seed_slot("v2-oasis-other-1", "1|1", dict(FIXED), active=True)
        with self.assertRaisesRegex(RuleViolationError, "oasis row"):
            gw.edit_slot_troops("ListOrganizer", list_name="v2-oasis-other-1", xy="1|1",
                                troops={"t4": 2, "t5": 1, "t6": 1}, village=self.v)
        self.assertEqual(page.read_slot_by_xy("v2-oasis-other-1", "1|1")["troops"], FIXED)
        with self.assertRaisesRegex(RuleViolationError, "must use the village canonical composition"):
            gw.add_slot("ListOrganizer", village=self.v, list_name="v2-oasis-other-1", xy="2|1",
                        troops={"t4": 4})

if __name__ == "__main__":
    unittest.main()
