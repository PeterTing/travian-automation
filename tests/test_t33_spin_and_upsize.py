"""T-33: surplus-held non-oasis lists back off instead of spinning; lumber counts toward lastRaid haul."""

import unittest

from tests import MEMORY
from tests.test_manual_farm_optimizer import flist, metrics, plan, slot
from travian.modules import farm_list as farm
from travian.modules import farm_send as lane_module
from travian.modules import manual_farm_optimizer as mfo
from travian.modules import patrol
from travian.modules.farm_send import SendLane

NOW = 1_797_500_000.0


class MidRng:
    def uniform(self, low, high):
        return (low + high) / 2

    def randint(self, low, high):
        return low


def _slot(list_id, sid, vid, troops, *, oasis=False):
    return {
        "list_id": list_id, "slot_id": sid, "x": sid, "y": 1, "active": True, "troops": dict(troops),
        "village_id": vid, "distance": 3.0, "target_name": "oasis" if oasis else "village",
        "is_oasis": oasis,
    }


class SurplusHoldBackoffTests(unittest.TestCase):
    def setUp(self):
        # v=18818: oasis list 898 uses t6; manual fat 1949 wants t4/t5/t6 but t6 surplus is 0.
        self.lists = [
            {"id": 898, "name": "oasis-wood-crop", "village_id": 18818, "sort_index": 0},
            {"id": 1949, "name": "fat", "village_id": 18818, "sort_index": 1},
        ]
        self.rows = [
            _slot(898, 1, 18818, {'t6': 5}, oasis=True),
            _slot(1949, 2, 18818, {'t4': 5, 't5': 5, 't6': 5}),
        ]
        self.sent = []
        self.surplus_reads = []
        self.home = {'t4': 3200, 't5': 350, 't6': 80}
        patches = [
            (farm, 'open_farm_lists', lambda page, fresh=False: None),
            (farm, 'list_farm_lists', lambda page: [dict(x) for x in self.lists]),
            (farm, 'fill_missing_rows', lambda page, lists, slots: slots),
            (patrol, 'red_sword_slots', lambda page: [dict(r) for r in self.rows]),
            (patrol, 'learn_village', lambda page, vid: self.surplus_reads.append(vid) or {'player': True, 'tribe': 3}),
            (patrol, '_home_troops', lambda page: dict(self.home)),
            (lane_module, 'send_rows', self.fake_send),
            (lane_module, 'surplus_rows_for_auto_dead', lambda rows, home, oasis_rows, **kw: []),
        ]
        self.saved = [(t, n, getattr(t, n)) for t, n, _ in patches]
        for t, n, v in patches:
            setattr(t, n, v)
        MEMORY['automations']['farm_list'] = {'enabled': True, 'rules': {}, 'send_notes': {}, 'last_sent': {}}

    def tearDown(self):
        for t, n, v in self.saved:
            setattr(t, n, v)

    def fake_send(self, page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
        self.sent.append((str(list_id), sorted(slot_ids)))
        return {'ok': True, 'raids_sent': len(slot_ids), 'arrivals': []}

    def page(self):
        class Page:
            def wait_for_timeout(self, ms):
                return None
        return Page()

    def test_oasis_and_fat_lists_share_one_start_all_clock(self):
        lane = SendLane(clock=lambda: NOW)
        wake = lane_module.send_round(self.page(), lane, notify=lambda t: None, clock=lambda: NOW, rng=MidRng())
        self.assertEqual(self.sent, [('898', ['1']), ('1949', ['2'])])
        self.assertEqual(lane.backoff, {})
        self.assertEqual(wake, NOW + 600)
        for step in range(1, 8):
            lane_module.send_round(self.page(), lane, notify=lambda t: None, clock=lambda s=step: NOW + 25 * s, rng=MidRng())
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.surplus_reads, [])

    def test_oasis_list_is_never_backed_off_by_surplus_hold(self):
        lane = SendLane(clock=lambda: NOW)
        lane_module.send_round(self.page(), lane, notify=lambda t: None, clock=lambda: NOW, rng=MidRng())
        self.assertNotIn('898', lane.backoff)
        self.sent.clear()
        lane_module.send_round(self.page(), lane, notify=lambda t: None, clock=lambda: NOW + 700, rng=MidRng())
        self.assertIn('898', [lid for lid, _ in self.sent])


class LumberHaulTests(unittest.TestCase):
    def test_live_graphql_shape_counts_lumber(self):
        # Live shape: raidedResources has lumber (wood is absent/None), clay, iron, crop.
        s = slot(1, 1, 112, 106, 't5', 2, haul=None, bmax=200)
        del s['last_raid_haul']
        s['raid_fields'] = {}
        s['lastRaid'] = {'icon': 1, 'raidedResources': {'lumber': 60, 'clay': 70, 'iron': 40, 'crop': 30}, 'bootyMax': 200}
        self.assertEqual(mfo._extract_last_raid_haul(s), 200)

    def test_full_row_with_lumber_upsizes_in_bounded_step_despite_low_history_avg(self):
        s = slot(1, 1, 112, 106, 't5', 2, haul=200, bmax=200)
        # History recorded before the lumber fix: avg haul looks low.
        p = plan([flist(1, 'dead')], [s], raid_metrics_by_vid={1001: metrics(1001, 10, 60.0, steady=60.0)})
        ups = [a for a in p.actions if a.action == 'update_troops']
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0].reason, 'upsize_full')
        self.assertEqual(ups[0].from_troops, 2)
        self.assertLessEqual(ups[0].to_troops, 2 + 3)
        self.assertGreater(ups[0].to_troops, 2)

    def test_low_fill_row_is_still_downsized_not_upsized(self):
        p = plan([flist(1, 'fat')], [slot(1, 1, -71, -99, 't4', 50, haul=91, bmax=3750)],
                 raid_metrics_by_vid={1001: metrics(1001, 6, 80.0, steady=70.0)},
                 village_tribes={1: 3})  # Teuton t4 raider
        ups = [a for a in p.actions if a.action == 'update_troops']
        self.assertEqual(len(ups), 1)
        self.assertTrue(ups[0].reason.startswith('downsize'))
        self.assertLess(ups[0].to_troops, 50)

    def test_patrol_js_counts_lumber(self):
        import inspect
        src = inspect.getsource(patrol)
        self.assertIn('rr.lumber || rr.wood', src)
