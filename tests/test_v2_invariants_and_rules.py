"""Stage 2 review fixes: planner rules + shadow invariants (each invariant proven to fire on a bad plan)."""
from __future__ import annotations

import unittest

from travian.v2.invariants import INVARIANT_NAMES, check_plan_invariants
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import (
    OasisMeta,
    OrganizePlan,
    PlannedList,
    PlannedRow,
    RaidStat,
    SlotRecord,
    TargetRecord,
    VillagePlan,
    VillageState,
)


def _row(xy, *, vid=18268, troops=None, active=True, oasis=False, kind=None, src_active=True,
         clearing=False, full=False, orig=None, waves=1, natars=False):
    x, y = (int(p) for p in xy.split("|"))
    t = dict(troops or {"t4": 10})
    return PlannedRow(
        village_id=vid, xy=xy, x=x, y=y, dx=1, dy=1, distance=5.0, is_oasis=oasis,
        oasis_kind=kind, is_natars=natars, player_id=None, troops=t, orig_troops=dict(orig or t),
        rt_hours=0.5, waves=waves, expected_cycle_res=100.0, effective_cycle_res=100.0,
        efficiency=10.0, active=active, source_was_active=src_active, clearing_verified=clearing,
        full_bag=full,
    )


def _plan(lists, vid=18268, tribe=3, q_red=None):
    plan = OrganizePlan(mode="same_unit")
    plan.villages[vid] = VillagePlan(
        village_id=vid, village_name="02", tribe=tribe, lists=lists, quarantine_red=list(q_red or [])
    )
    return plan


def _village(vid=18268, tribe=3, total=None, home=None):
    return VillageState(vid, "02", tribe, 0, 0, dict(total or {"t4": 5000, "t1": 1000}), dict(home or {"t4": 4000}))


def _check(plan, *, villages=None, slots=None, targets=None, raid_stats=None):
    return check_plan_invariants(
        plan,
        villages=villages or {18268: _village()},
        slots=slots or [],
        targets=targets or {},
        raid_stats=raid_stats or {},
    )


class TestInvariantsFireOnBadPlans(unittest.TestCase):
    def test_good_plan_has_zero_violations(self):
        plan = _plan([
            PlannedList("v2-oasis-brick-iron-1", "oasis_brick_iron", True, [_row("1|1", oasis=True, kind="brick_iron")]),
            PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2")]),
        ])
        v, c, counts = _check(plan)
        self.assertEqual(v, [])
        self.assertEqual(c, [])
        self.assertEqual(set(counts), set(INVARIANT_NAMES))

    def _fires(self, name, plan, **kw):
        v, _c, counts = _check(plan, **kw)
        self.assertGreater(counts[name], 0, f"{name} did not fire: {v}")

    def test_disabled_village(self):
        self._fires("disabled_village", _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2", vid=11607)])], vid=11607))

    def test_asi(self):
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2")])])
        self._fires("asi_never_raided", plan, targets={"2|2": TargetRecord("2|2", 2, 2, alliance_id=19)})

    def test_koala_opened(self):
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2", src_active=False)])])
        self._fires("koala_conquered_removed", plan, targets={"2|2": TargetRecord("2|2", 2, 2, alliance_name="KOALA")})

    def test_min_troop_floor(self):
        # Gaul t1 attack 15 < 60 -> floor 2
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2", troops={"t1": 1})])])
        self._fires("min_troop_floor", plan)

    def test_clearing_before_open(self):
        plan = _plan([PlannedList("v2-oasis-other-1", "oasis_other", True,
                                  [_row("3|3", oasis=True, kind="other", src_active=False, clearing=False)])])
        self._fires("clearing_before_oasis_open", plan)

    def test_full_bag_downsized(self):
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("-136|-31", troops={"t4": 14}, full=True)])])
        live = [SlotRecord(18268, 2241, "auto-dead-1-10", 1, -136, -31, "-136|-31", troops={"t4": 184}, active=False)]
        self._fires("full_bag_never_downsized", plan, slots=live,
                    raid_stats={"-136|-31": RaidStat("-136|-31", consecutive_full_bags=3, last_sent_troops={"t4": 184})})

    def test_mixed_list(self):
        pl = PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2"), _row("4|4", active=False)])
        _v, c, counts = _check(_plan([pl]))
        self.assertGreater(counts["no_mixed_active_inactive_lists"], 0)
        self.assertTrue(c)

    def test_active_holding_row(self):
        live = [SlotRecord(18268, 2259, "auto-dead-waiting", 1, 9, 9, "9|9", troops={"t4": 2}, active=True)]
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2")])])
        self._fires("no_active_holding_rows", plan, slots=live)

    def test_affordability(self):
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2", troops={"t4": 150}, waves=3)])])
        self._fires("affordable_within_home_troops", plan, villages={18268: _village(total={"t4": 100})})

    def test_oasis_dead_mixed(self):
        plan = _plan([PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2"), _row("3|3", oasis=True, kind="other")])])
        self._fires("oasis_dead_never_mixed", plan)

    def test_clay_iron_split(self):
        plan = _plan([PlannedList("v2-oasis-brick-iron-1", "oasis_brick_iron", True,
                                  [_row("1|1", oasis=True, kind="brick_iron"), _row("3|3", oasis=True, kind="other")])])
        self._fires("clay_iron_oasis_split", plan)

    def test_oasis_after_dead(self):
        plan = _plan([
            PlannedList("v2-dead-e5-20", "dead", True, [_row("2|2")]),
            PlannedList("v2-oasis-other-1", "oasis_other", True, [_row("3|3", oasis=True, kind="other")]),
        ])
        self._fires("oasis_lists_before_dead_lists", plan)

    def test_row_cap(self):
        rows = [_row(f"{i}|0") for i in range(101)]
        self._fires("list_row_cap_100", _plan([PlannedList("v2-dead-e5-20", "dead", True, rows)]))

    def test_duplicate(self):
        plan = _plan([PlannedList("a", "dead", True, [_row("2|2")]), PlannedList("b", "dead", True, [_row("2|2")])])
        self._fires("no_duplicate_rows", plan)

    def test_quarantine_active(self):
        q = _row("5|5", active=True)
        self._fires("quarantine_rows_inactive", _plan([PlannedList("a", "dead", True, [_row("2|2")])], q_red=[q]))


def _slot(xy, lid, lname, troops, active, vid=18268):
    x, y = (int(p) for p in xy.split("|"))
    return SlotRecord(vid, lid, lname, abs(hash(xy)) % 100000, x, y, xy, troops=dict(troops), active=active, icon=1)


class TestPlannerRules(unittest.TestCase):
    def test_same_unit_keeps_counts_and_enforces_floor(self):
        v = _village(tribe=3)
        slots = [
            _slot("82|-67", 2168, "dead", {"t4": 16, "t6": 1}, False),
            _slot("7|7", 1181, "dead", {"t1": 1}, True),  # Gaul t1 atk 15 -> floor 2
        ]
        plan = ListOrganizer(mode="same_unit").organize(villages={18268: v}, slots=slots, targets={}, oasis_meta={}, raid_stats={})
        rows = {r.xy: r for pl in plan.villages[18268].lists for r in pl.rows}
        self.assertEqual(rows["82|-67"].troops.get("t4"), 16)
        self.assertGreaterEqual(rows["7|7"].troops.get("t1", 0), 2)

    def test_closed_oasis_not_opened_without_verified_clearing(self):
        v = VillageState(18818, "09-3C", 7, 0, 0, {"t5": 1000, "t4": 1000}, {"t5": 1000})
        slots = [_slot("116|142", 1398, "oasis-wood-crop", {"t5": 1}, False, vid=18818)]
        om = {"116|142": OasisMeta("116|142", "wood_crop", {})}
        plan = ListOrganizer(mode="same_unit").organize(
            villages={18818: v}, slots=slots, targets={}, oasis_meta=om, raid_stats={}
        )
        rows = [(pl, r) for pl in plan.villages[18818].lists for r in pl.rows if r.xy == "116|142"]
        self.assertTrue(rows)
        pl, r = rows[0]
        self.assertFalse(pl.active)
        self.assertTrue(r.needs_clearing)
        _v, _c, counts = check_plan_invariants(
            plan, villages={18818: v}, slots=slots, targets={}, raid_stats={}
        )
        self.assertEqual(counts["clearing_before_oasis_open"], 0)

    def test_closed_oasis_opened_after_verified_clearing(self):
        v = VillageState(18818, "09-3C", 7, 0, 0, {"t5": 1000, "t4": 1000}, {"t5": 1000})
        slots = [_slot("116|142", 1398, "oasis-wood-crop", {"t5": 1}, False, vid=18818)]
        om = {"116|142": OasisMeta("116|142", "wood_crop", {}, clearing_verified=True)}
        plan = ListOrganizer(mode="same_unit").organize(
            villages={18818: v}, slots=slots, targets={}, oasis_meta=om, raid_stats={}
        )
        pl, r = [(pl, r) for pl in plan.villages[18818].lists for r in pl.rows if r.xy == "116|142"][0]
        self.assertTrue(pl.active)

    def test_full_bag_row_scaled_up_to_3x_and_never_below_current(self):
        v = _village(tribe=3)
        slots = [_slot("-136|-31", 2241, "auto-dead-1-10", {"t4": 184}, False)]
        rs = {"-136|-31": RaidStat("-136|-31", n=6, avg_haul=8000, avg_cap=13800, consecutive_full_bags=3,
                                  last_sent_troops={"t4": 184})}
        plan = ListOrganizer(mode="same_unit").organize(
            villages={18268: v}, slots=slots, targets={}, oasis_meta={}, raid_stats=rs
        )
        pl, r = [(pl, r) for pl in plan.villages[18268].lists for r in pl.rows if r.xy == "-136|-31"][0]
        self.assertTrue(pl.active)
        self.assertGreaterEqual(r.troops["t4"], 552)
        _v, _c, counts = check_plan_invariants(plan, villages={18268: v}, slots=slots, targets={}, raid_stats=rs)
        self.assertEqual(counts["full_bag_never_downsized"], 0)

    def test_full_bag_upsize_capped_by_home_troops(self):
        v = _village(tribe=3, total={"t4": 5000}, home={"t4": 300})
        slots = [_slot("-136|-31", 2241, "auto-dead-1-10", {"t4": 184}, False)]
        rs = {"-136|-31": RaidStat("-136|-31", consecutive_full_bags=3, last_sent_troops={"t4": 184})}
        plan = ListOrganizer(mode="same_unit").organize(
            villages={18268: v}, slots=slots, targets={}, oasis_meta={}, raid_stats=rs
        )
        r = [r for pl in plan.villages[18268].lists for r in pl.rows if r.xy == "-136|-31"][0]
        self.assertGreaterEqual(r.troops["t4"], 184)
        self.assertLessEqual(r.troops["t4"], 300)


if __name__ == "__main__":
    unittest.main()
