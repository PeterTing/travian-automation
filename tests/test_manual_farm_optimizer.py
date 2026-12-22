"""Unit tests for the unified manual non-oasis farm-list optimizer and the
auto-dead-* live-slot preference fix (active managed row wins over inactive copies)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from travian.automations.dead_farm import _managed_list_rank, _prefer_live_managed_slot
from travian.modules import manual_farm_optimizer as mfo
from travian.modules.dead_farm_combat import solve_min_zero_loss_troops
from travian.modules.dead_farm_map import DeadFarmStore, RaidMetrics

SERVER = "https://rog.x1.asia.travian.com"


def metrics(vid, raids, avg, steady=None):
    return RaidMetrics(
        village_id=vid, window_hours=168.0, raid_count=raids, total_haul=int(raids * avg),
        avg_haul=avg, avg_fill_ratio=None, any_red_or_yellow=False, last_raid_at=None,
        last_raid_haul=None, last_raid_capacity=None, last_raid_fill_ratio=None,
        last_raid_sword=None, steady_haul=steady,
    )


def slot(lid, sid, x, y, unit, n, *, active=True, icon="1", haul=100, bmax=1000, tid=None, dist=10.0, vid=1):
    troops = {f"t{i}": 0 for i in range(1, 11)}
    troops[unit] = n
    return {
        "list_id": lid, "village_id": vid, "slot_id": sid, "target_id": tid if tid is not None else 1000 + sid,
        "x": x, "y": y, "distance": dist, "icon": icon, "last_raid_haul": haul,
        "last_raid_booty_max": bmax, "active": active, "troops": troops, "is_oasis": False,
    }


def flist(lid, name, vid=1):
    return {"id": lid, "name": name, "village_id": vid}


def plan(lists, slots, **kw):
    kw.setdefault("village_tribes", {1: 1, 2: 1})
    kw.setdefault("own_alliance_ids", {19})
    kw.setdefault("own_player_ids", {1632})
    return mfo.build_manual_optimization_plan(lists, slots, **kw)


class ListExclusionTests(unittest.TestCase):
    def test_manual_non_oasis_lists_are_optimizable(self):
        for name in ("dead", "dead-h", "dead-tt", "dead-tk", "fat", "fat-imp", ">5000 tt",
                     "dead - cav<20", "dead - cav>20", "natar", "Natars", "next target"):
            self.assertTrue(mfo.is_optimizable_manual_list(flist(1, name), []), name)

    def test_oasis_and_auto_dead_lists_are_excluded(self):
        for name in ("oasis-1", "oasis-2", "oasis-wood-crop", "wood-crop", "brick-iron",
                     "auto-dead-1-10", "auto-dead-probe", "auto-dead-failed", "auto-dead-pending", "scout"):
            self.assertFalse(mfo.is_optimizable_manual_list(flist(1, name), []), name)

    def test_list_with_oasis_rows_is_excluded(self):
        rows = [dict(slot(1, 1, 5, 5, "t1", 5), is_oasis=True, target_name="oasis")]
        self.assertFalse(mfo.is_optimizable_manual_list(flist(1, "mixed"), rows))

    def test_plan_never_emits_actions_for_oasis_or_auto_dead(self):
        lists = [flist(1, "oasis-wood-crop"), flist(2, "auto-dead-1-10"), flist(3, "dead")]
        slots = [
            slot(1, 11, 1, 1, "t1", 50, haul=0, bmax=2500),
            slot(2, 21, 2, 2, "t5", 59, haul=10, bmax=5900),
            slot(3, 31, 3, 3, "t1", 5, haul=5, bmax=250, icon="3"),
        ]
        p = plan(lists, slots)
        self.assertEqual({a.list_id for a in p.actions}, {3})


class GuardTests(unittest.TestCase):
    def test_asi_by_alliance_id_is_deactivated(self):
        p = plan([flist(1, "next target")], [slot(1, 1, 126, -92, "t1", 3)],
                 snapshot_by_coord={(126, -92): {"alliance_id": 19, "player_id": 5}})
        self.assertEqual([(a.action, a.reason) for a in p.actions], [("delete", "own_alliance_asi")])

    def test_asi_by_name_and_own_player_are_deactivated(self):
        p = plan([flist(1, "dead")],
                 [slot(1, 1, 1, 1, "t1", 3), slot(1, 2, 2, 2, "t1", 3)],
                 snapshot_by_coord={(1, 1): {"alliance_name": "asi"}, (2, 2): {"player_id": 1632}})
        self.assertEqual(sorted(a.reason for a in p.actions), ["own_alliance_asi", "own_alliance_asi"])

    def test_asi_guard_wins_over_sizing(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t1", 50, haul=5, bmax=2500)],
                 snapshot_by_coord={(1, 1): {"alliance_id": 19}})
        self.assertEqual(len(p.actions), 1)
        self.assertEqual(p.actions[0].action, "delete")

    def test_koala_is_not_treated_as_own_alliance(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 108, 90, "t5", 5, haul=300, bmax=500)],
                 snapshot_by_coord={(108, 90): {"alliance_id": 7, "alliance_name": "KOALA"}})
        self.assertFalse(any(a.reason == "own_alliance_asi" for a in p.actions))

    def test_settler_placeholder_is_deactivated(self):
        p = plan([flist(1, "next target")], [slot(1, 1, 173, -95, "t10", 1, haul=None)])
        self.assertEqual([(a.action, a.reason) for a in p.actions], [("deactivate", "settler_placeholder")])

    def test_red_and_yellow_sword_lockout(self):
        p = plan([flist(1, "dead")],
                 [slot(1, 1, 1, 1, "t1", 3, icon="2"), slot(1, 2, 2, 2, "t1", 3, icon="3"),
                  slot(1, 3, 3, 3, "t1", 3, icon="1", haul=140, bmax=150)])
        swords = [a for a in p.actions if a.reason == "sword_loss"]
        self.assertEqual(sorted(a.slot_id for a in swords), [1, 2])
        self.assertTrue(all(a.action == "deactivate" for a in swords))

    def test_inactive_rows_are_ignored(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t1", 3, active=False, icon="3")])
        self.assertEqual(p.actions, [])
        self.assertEqual(p.active_rows_inspected, 0)


class ZeroHaulTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "df.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def add_raids(self, vid, hauls):
        now = time.time()
        with self.store._connect() as conn:
            for i, h in enumerate(hauls):
                conn.execute(
                    "INSERT INTO raid_history (server, village_id, farm_list_name, source_village_id, haul_total, carry_capacity, sword_color, raided_at) "
                    "VALUES (?, ?, 'dead', 1, ?, 150, 'green', ?)",
                    (SERVER, vid, h, now - 600 * (len(hauls) - i)),
                )

    def test_three_consecutive_zero_raids_lock_out(self):
        self.add_raids(501, [0, 0, 0])
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t4", 2, haul=0, bmax=150, tid=501)],
                 store=self.store, server=SERVER)
        self.assertEqual([a.reason for a in p.actions], ["zero_haul_cranny"])

    def test_recent_positive_raid_breaks_zero_streak(self):
        self.add_raids(502, [0, 0, 0, 71])
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t4", 2, haul=0, bmax=150, tid=502)],
                 store=self.store, server=SERVER)
        self.assertFalse(any(a.reason == "zero_haul_cranny" for a in p.actions))

    def test_positive_live_last_haul_is_not_locked(self):
        self.add_raids(503, [0, 0, 0, 0])
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t4", 2, haul=40, bmax=150, tid=503)],
                 store=self.store, server=SERVER)
        self.assertFalse(any(a.reason == "zero_haul_cranny" for a in p.actions))

    def test_long_term_near_zero_average_locks_out(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t4", 2, haul=0, bmax=150, tid=504)],
                 raid_metrics_by_vid={504: metrics(504, 6, 2.0)})
        self.assertEqual([a.reason for a in p.actions], ["zero_haul_cranny"])


class DedupeTests(unittest.TestCase):
    def test_cross_list_duplicate_keeps_closer_row(self):
        lists = [flist(1181, "dead", vid=18268), flist(1743, "dead", vid=16572)]
        slots = [
            slot(1181, 1, 118, 103, "t4", 2, dist=30.0, vid=18268, haul=20, bmax=150),
            slot(1743, 2, 118, 103, "t5", 1, dist=12.0, vid=16572, haul=20, bmax=100),
        ]
        p = plan(lists, slots)
        dups = [a for a in p.actions if a.reason == "cross_list_duplicate"]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0].list_id, 1181)
        self.assertEqual(dups[0].action, "delete")

    def test_inactive_duplicate_keeps_higher_efficiency_and_deletes_loser(self):
        lists = [flist(1181, "dead", vid=18268), flist(1743, "dead", vid=16572)]
        slots = [
            slot(1181, 1, 118, 103, "t4", 2, dist=30.0, vid=18268, haul=20, bmax=150),
            slot(1743, 2, 118, 103, "t5", 1, dist=12.0, vid=16572, active=False, haul=20, bmax=100),
        ]
        p = plan(lists, slots)
        dups = [a for a in p.actions if a.reason == "cross_list_duplicate"]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0].list_id, 1181)
        self.assertEqual(dups[0].action, "delete")

    def test_oasis_rows_do_not_create_duplicates(self):
        lists = [flist(1, "oasis-1"), flist(2, "dead")]
        slots = [slot(1, 1, 5, 5, "t1", 5), slot(2, 2, 5, 5, "t1", 5, haul=200, bmax=250)]
        p = plan(lists, slots)
        self.assertFalse(any(a.reason == "cross_list_duplicate" for a in p.actions))


class SizingTests(unittest.TestCase):
    # Roman legionnaire t1 carries 50.
    def test_downsize_low_fill_uses_steady_haul(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t1", 5, haul=20, bmax=250)],
                 raid_metrics_by_vid={1001: metrics(1001, 10, 25.0, steady=20.0)})
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual(len(ups), 1)
        a = ups[0]
        self.assertEqual(a.reason, "downsize_low_fill")
        self.assertEqual(a.unit, "t1")
        self.assertEqual(a.to_troops, 2)  # ceil(20/50*1.15) = 1, raised to base-defence floor n_min = 2
        self.assertLess(a.to_troops, a.from_troops)

    def test_downsize_respects_passive_defense_floor(self):
        target = {"residence_level": 10, "tribe_id": 3, "population": 300}
        sol = solve_min_zero_loss_troops(attacker_tribe=1, unit="t5", defender_tribe=3,
                                         wall_level=0, residence_level=10,
                                         attacker_pop=500.0, defender_pop=300.0)
        self.assertGreater(sol.n_min, 10)
        p = plan([flist(1, "dead")], [slot(1, 1, 108, 90, "t5", sol.n_min + 20, haul=100, bmax=(sol.n_min + 20) * 100)],
                 raid_metrics_by_vid={1001: metrics(1001, 20, 300.0, steady=300.0)},
                 target_by_coord={(108, 90): target})
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual(len(ups), 1)
        self.assertGreaterEqual(ups[0].to_troops, sol.n_min)

    def test_row_at_defense_floor_is_not_reduced(self):
        target = {"residence_level": 10, "tribe_id": 3, "population": 300}
        sol = solve_min_zero_loss_troops(attacker_tribe=1, unit="t5", defender_tribe=3,
                                         wall_level=0, residence_level=10,
                                         attacker_pop=500.0, defender_pop=300.0)
        p = plan([flist(1, "dead")], [slot(1, 1, 108, 90, "t5", sol.n_min, haul=100, bmax=sol.n_min * 100)],
                 raid_metrics_by_vid={1001: metrics(1001, 20, 300.0, steady=300.0)},
                 target_by_coord={(108, 90): target})
        self.assertFalse(any(a.action == "update_troops" and a.to_troops < sol.n_min for a in p.actions))

    def test_single_sample_downsize(self):
        p = plan([flist(1, "fat")], [slot(1, 1, 95, 103, "t5", 50, haul=500, bmax=5000)])
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0].reason, "downsize_low_fill_single")
        self.assertEqual(ups[0].to_troops, 7)  # ceil(500/100*1.25)

    def test_healthy_fill_is_left_alone(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t1", 5, haul=150, bmax=250)],
                 raid_metrics_by_vid={1001: metrics(1001, 10, 150.0, steady=150.0)})
        self.assertEqual(p.actions, [])

    def test_gentle_upsize_when_consistently_full(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 112, 106, "t5", 2, haul=190, bmax=200)],
                 raid_metrics_by_vid={1001: metrics(1001, 10, 195.0, steady=195.0)})
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0].reason, "upsize_full")
        self.assertGreater(ups[0].to_troops, 2)
        self.assertLessEqual(ups[0].to_troops, 2 + 3)

    def test_no_upsize_without_green_icon(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t5", 2, icon="", haul=190, bmax=200)],
                 raid_metrics_by_vid={1001: metrics(1001, 10, 195.0, steady=195.0)})
        self.assertFalse(any(a.action == "update_troops" for a in p.actions))

    def test_multi_unit_rows_are_proportionally_downsized(self):
        s = slot(1, 1, 1, 1, "t1", 8, haul=200, bmax=1000)
        s["troops"]["t2"] = 8
        p = plan([flist(1, "dead")], [s])
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual(len(ups), 1)
        self.assertTrue(ups[0].reason.startswith("downsize_low_fill_multi"))
        self.assertIsNotNone(ups[0].to_troops_map)
        self.assertLess(sum(ups[0].to_troops_map.values()), 16)

    def test_multi_unit_with_siege_is_not_resized(self):
        s = slot(1, 1, 1, 1, "t1", 5, haul=5, bmax=500)
        s["troops"]["t8"] = 2
        p = plan([flist(1, "dead")], [s])
        self.assertFalse(any(a.action == "update_troops" for a in p.actions))

    def test_plan_is_idempotent_after_applying(self):
        s = slot(1, 1, 1, 1, "t1", 5, haul=20, bmax=250)
        m = {1001: metrics(1001, 10, 25.0, steady=20.0)}
        p1 = plan([flist(1, "dead")], [s], raid_metrics_by_vid=m)
        a = [x for x in p1.actions if x.action == "update_troops"][0]
        s2 = slot(1, 1, 1, 1, "t1", a.to_troops, haul=20, bmax=a.to_troops * 50)
        p2 = plan([flist(1, "dead")], [s2], raid_metrics_by_vid=m)
        self.assertFalse(any(x.action == "update_troops" for x in p2.actions))

    def test_deactivations_are_ordered_before_resizing_and_asi_first(self):
        lists = [flist(1, "dead")]
        slots = [slot(1, 1, 1, 1, "t1", 50, haul=500, bmax=2500),
                 slot(1, 2, 2, 2, "t1", 3, icon="3"),
                 slot(1, 3, 3, 3, "t1", 3)]
        p = plan(lists, slots, snapshot_by_coord={(3, 3): {"alliance_id": 19}})
        self.assertEqual([a.reason for a in p.actions][:2], ["own_alliance_asi", "sword_loss"])
        self.assertEqual(p.actions[-1].action, "update_troops")


class FakeLocator:
    def __init__(self, page, kind):
        self.page = page
        self.kind = kind

    @property
    def last(self):
        return self

    def count(self):
        if self.kind == "slot":
            return 1 if self.page.drawn >= self.page.slot_appears_at else 0
        return self.page.drawn

    def scroll_into_view_if_needed(self, timeout=None):
        if self.page.grows:
            self.page.drawn += 5


class FakePage:
    def __init__(self, slot_appears_at, grows=True, drawn=5):
        self.slot_appears_at = slot_appears_at
        self.grows = grows
        self.drawn = drawn
        self.scrolls = 0

    def locator(self, sel):
        if sel.startswith("tr.slot:has"):
            return FakeLocator(self, "slot")
        page = self

        class Rows(FakeLocator):
            def scroll_into_view_if_needed(self, timeout=None):
                page.scrolls += 1
                super().scroll_into_view_if_needed(timeout)
        return Rows(self, "rows")

    def wait_for_timeout(self, ms):
        pass


class ScrollTests(unittest.TestCase):
    def test_row_already_drawn(self):
        page = FakePage(slot_appears_at=0)
        self.assertTrue(mfo._scroll_slot_into_dom(page, 10, 55))
        self.assertEqual(page.scrolls, 0)

    def test_scrolls_until_virtualized_row_is_drawn(self):
        page = FakePage(slot_appears_at=20)
        self.assertTrue(mfo._scroll_slot_into_dom(page, 10, 55))
        self.assertGreater(page.scrolls, 0)

    def test_gives_up_when_list_stops_growing(self):
        page = FakePage(slot_appears_at=999, grows=False)
        self.assertFalse(mfo._scroll_slot_into_dom(page, 10, 55))
        self.assertLessEqual(page.scrolls, 4)


class ApplyGuardTests(unittest.TestCase):
    def test_dry_run_changes_nothing(self):
        p = plan([flist(1, "dead")], [slot(1, 1, 1, 1, "t1", 3, icon="3")])
        s = mfo.apply_manual_optimization_plan(None, p, dry_run=True)
        self.assertEqual(s["planned"], 1)
        self.assertEqual(s["deactivated"], 0)

    def test_apply_refuses_oasis_and_auto_dead_lists(self):
        lists = [flist(1, "oasis-1"), flist(2, "auto-dead-1-10")]
        actions = [
            mfo.ManualSlotAction("deactivate", 1, "oasis-1", 1, 11, 1, 1, "t1", 5, 0, "sword_loss"),
            mfo.ManualSlotAction("update_troops", 2, "auto-dead-1-10", 1, 21, 2, 2, "t5", 59, 5, "downsize_low_fill"),
        ]
        p = mfo.ManualOptimizationPlan(2, 2, actions)
        with mock.patch("travian.modules.farm_list.open_farm_lists"), \
             mock.patch("travian.modules.farm_list.deactivate_slot") as deact, \
             mock.patch.object(mfo, "_edit_manual_slot_troops_ui") as edit:
            s = mfo.apply_manual_optimization_plan(object(), p, farm_lists=lists, slots=[], dry_run=False)
        deact.assert_not_called()
        edit.assert_not_called()
        self.assertEqual(s["deactivated"] + s["downsized"], 0)


class AutoDeadLiveSlotPreferenceTests(unittest.TestCase):
    P, F = "auto-dead-pending", "auto-dead-failed"

    def s(self, name, active, troops):
        return {"list_name": name, "active": active, "unit": "t4", "troops": troops}

    def test_active_tier_row_beats_later_inactive_probe_copy(self):
        active = self.s("auto-dead-1-10", True, 67)
        inactive = self.s("auto-dead-probe", False, 50)
        self.assertIs(_prefer_live_managed_slot(active, inactive, self.P, self.F), active)
        self.assertIs(_prefer_live_managed_slot(inactive, active, self.P, self.F), active)

    def test_inactive_failed_copy_does_not_hide_active_row(self):
        active = self.s("auto-dead-1-10", True, 11)
        failed = self.s("auto-dead-failed", False, 59)
        self.assertIs(_prefer_live_managed_slot(active, failed, self.P, self.F), active)

    def test_between_active_rows_higher_tier_rank_wins(self):
        probe = self.s("auto-dead-probe", True, 5)
        tier = self.s("auto-dead-1-10", True, 3)
        self.assertIs(_prefer_live_managed_slot(probe, tier, self.P, self.F), tier)

    def test_rank_order(self):
        ranks = [_managed_list_rank(n, self.P, self.F) for n in (self.P, "auto-dead-probe", self.F, "auto-dead-1-10")]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(len(set(ranks)), 4)


if __name__ == "__main__":
    unittest.main()


class ZeroLossFloorTests(unittest.TestCase):
    """683f9c7 / c517d14: wall = 0 still has base defence 10, so t1 floor is >= 2."""

    def test_floor_with_wall_zero_is_at_least_two_for_t1(self):
        for tribe in (1, 2, 3, 6, 7):
            n = mfo._zero_loss_floor(
                attacker_tribe=tribe, unit="t1", defender_tribe=1, wall_level=0,
                residence_level=0, attacker_pop=500.0, defender_pop=50.0,
            )
            self.assertGreaterEqual(n, 2, tribe)

    def test_unscouted_target_is_not_downsized_to_one(self):
        # No defence record at all (unscouted manual target) -> defaults were treated as wall 0.
        p = plan([flist(1, "dead", vid=1)], [slot(1, 1, 1, 1, "t1", 5, haul=5, bmax=250)],
                 village_tribes={1: 7},
                 raid_metrics_by_vid={1001: metrics(1001, 10, 5.0, steady=5.0)})
        for a in p.actions:
            if a.action == "update_troops":
                self.assertGreaterEqual(a.to_troops, 2)

    def test_active_row_below_floor_is_restored(self):
        p = plan([flist(1, "dead", vid=1)], [slot(1, 1, -90, 68, "t1", 1, haul=40, bmax=50)],
                 village_tribes={1: 7})
        ups = [a for a in p.actions if a.action == "update_troops"]
        self.assertEqual([(a.reason, a.from_troops, a.to_troops) for a in ups], [("restore_below_n_min", 1, 2)])

    def test_inactive_row_below_floor_is_restored_without_activation(self):
        p = plan([flist(1, "dead", vid=1)], [slot(1, 1, -90, 68, "t1", 1, active=False, icon="3", haul=0, bmax=0)],
                 village_tribes={1: 7})
        self.assertEqual([(a.action, a.reason, a.to_troops) for a in p.actions],
                         [("update_troops", "restore_inactive_below_n_min", 2)])

    def test_inactive_row_at_floor_is_left_alone(self):
        p = plan([flist(1, "dead", vid=1)], [slot(1, 1, -90, 68, "t1", 2, active=False, icon="3", haul=0, bmax=0)],
                 village_tribes={1: 7})
        self.assertEqual(p.actions, [])


class SlotMenuDomClickTests(unittest.TestCase):
    def test_menu_click_refinds_row_by_slot_id(self):
        seen = {}

        class P:
            def evaluate(self, js, arg=None):
                seen["js"] = js
                seen["arg"] = arg
                return True
        self.assertTrue(mfo._slot_menu_dom_click(P(), 12345))
        self.assertIn('data-slot-id="', seen["js"])
        self.assertEqual(seen["arg"], "12345")

    def test_menu_click_returns_false_when_evaluate_throws(self):
        class P:
            def evaluate(self, js, arg=None):
                raise RuntimeError("detached")
        self.assertFalse(mfo._slot_menu_dom_click(P(), 1))
        self.assertFalse(mfo._edit_entry_dom_click(P()))
