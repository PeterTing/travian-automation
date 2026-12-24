import tempfile
import unittest
from pathlib import Path

from tests.test_dead_farm_scout import DEFENSE_CLEAN_HTML_EN
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import (
    SCOUT_INFLIGHT_HOURS,
    SCOUT_MODE_RESOURCES,
    SCOUT_OUTGOING_RECHECK_HOURS,
    STATE_SCOUT_RES_QUEUED,
    apply_scout_report,
    parse_scout_report_html,
    plan_next_scouts,
    scout_dispatch_deadline,
)


class OutgoingScoutRecheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "t.sqlite3")
        self.server = "https://example.travian.com"
        self.store.upsert_candidate(
            self.server,
            DeadFarmCandidate(
                village_id=9016,
                x=82,
                y=-67,
                tribe_id=5,
                village_name="obs",
                player_id=1,
                player_name="Natars",
                alliance_id=None,
                alliance_name=None,
                population=100,
                inactive_days=0,
                distance=20.0,
            ),
            pending_list_name="manual:觀察",
            now=1000.0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_deadline_helper_distinguishes_overview_deferral_from_confirmed_send(self):
        ts = 1_700_000_000.0
        self.assertEqual(
            scout_dispatch_deadline(ts, already_outgoing=True),
            ts + SCOUT_OUTGOING_RECHECK_HOURS * 3600.0,
        )
        self.assertLess(SCOUT_OUTGOING_RECHECK_HOURS, 2.0)
        self.assertEqual(
            scout_dispatch_deadline(ts, already_outgoing=False),
            ts + SCOUT_INFLIGHT_HOURS * 3600.0,
        )

    def test_overlapping_defense_scout_does_not_strand_resource_scout_for_30h(self):
        # Wave 1a: initial defense scout returns -> queued for resource scout with no deadline.
        plan_next_scouts(self.store, self.server, now=1001.0)
        t1 = 2000.0
        tr1 = apply_scout_report(
            self.store, self.server, 9016, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=t1
        )
        self.assertEqual(tr1.new_state, STATE_SCOUT_RES_QUEUED)
        self.assertIsNone(self.store.get_target(self.server, 9016)["next_scout_after"])

        # Wave 2 sees overlapping defense scout #2 in rally overview -> short recheck, not 30h.
        self.store.update_target(
            self.server,
            9016,
            next_scout_after=scout_dispatch_deadline(t1, already_outgoing=True),
        )

        # Defense scout #2 lands 45m later -> deadline stays short (not 30h).
        t2 = t1 + 2700.0
        tr2 = apply_scout_report(
            self.store, self.server, 9016, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=t2
        )
        self.assertEqual(tr2.new_state, STATE_SCOUT_RES_QUEUED)
        next_after = self.store.get_target(self.server, 9016)["next_scout_after"]
        self.assertEqual(next_after, t1 + SCOUT_OUTGOING_RECHECK_HOURS * 3600.0)

        # Before recheck expires, no duplicate scout is emitted.
        self.assertEqual(plan_next_scouts(self.store, self.server, now=t2 + 60.0), [])
        # Immediately after the short recheck window, resource scout is planned.
        due = plan_next_scouts(self.store, self.server, now=next_after + 1.0)
        self.assertEqual([(a.village_id, a.mode) for a in due], [(9016, SCOUT_MODE_RESOURCES)])

    def test_confirmed_resource_send_keeps_full_inflight_window_on_stale_defense_report(self):
        plan_next_scouts(self.store, self.server, now=1001.0)
        t1 = 2000.0
        apply_scout_report(
            self.store, self.server, 9016, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=t1
        )
        self.store.update_target(
            self.server,
            9016,
            next_scout_after=scout_dispatch_deadline(t1, already_outgoing=False),
        )
        t2 = t1 + 1800.0
        apply_scout_report(
            self.store, self.server, 9016, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=t2
        )
        self.assertEqual(
            self.store.get_target(self.server, 9016)["next_scout_after"],
            t1 + SCOUT_INFLIGHT_HOURS * 3600.0,
        )
        self.assertEqual(plan_next_scouts(self.store, self.server, now=t1 + 3600.0 * 2), [])

    def test_dead_farm_uses_overview_deferral_deadline(self):
        src = Path("travian/automations/dead_farm.py").read_text(encoding="utf-8")
        self.assertIn("scout_dispatch_deadline(float(ts), already_outgoing=True)", src)
        self.assertIn("scout_dispatch_deadline(float(ts), already_outgoing=False)", src)


if __name__ == "__main__":
    unittest.main()
