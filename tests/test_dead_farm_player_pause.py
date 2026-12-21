"""Unit tests for the player-wide troop pause (travian.modules.dead_farm_player_pause).

Written after live verification on Mac Studio (2026-12-21 00:2x Taipei): the first live cycle
paused dead@17314 -83|66 (Cloud_2k), auto-dead-1-10@16572 108|90 (Yuu) and
auto-dead-probe@18256 -3|25 (ChaosOutlaw), and sent one Telegram alert per player.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from travian.modules import dead_farm_player_pause as pp
from travian.modules.dead_farm_map import DeadFarmStore, MapVillage

SERVER = "https://rog.x1.asia.travian.com"


def village(vid, x, y, pid, pname, alliance=None):
    return MapVillage(
        field_id=vid, x=x, y=y, tribe_id=1, village_id=vid, village_name=f"v{vid}",
        player_id=pid, player_name=pname, alliance_id=None, alliance_name=alliance,
        population=100,
    )


def slot(lid, sid, x, y, *, active=True, icon="1", tid=None, oasis=False):
    return {
        "list_id": lid, "slot_id": sid, "x": x, "y": y, "active": active, "icon": icon,
        "target_id": tid, "is_oasis": oasis, "troops": {"t5": 10}, "raid_at": "",
    }


def flist(lid, name, vid=1):
    return {"id": lid, "name": name, "village_id": vid}


class FakeUI:
    """Records deactivate calls instead of driving the browser."""

    def __init__(self):
        self.calls = []

    def deactivate(self, page, list_id, slot_id):
        self.calls.append((int(list_id), slot_id))
        return "closed"


class PlayerPauseTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "dead_farms.sqlite3")
        # Player 500 "Wolf" owns three villages; player 600 "Bear" owns two; Natars = player 1.
        self.store.ingest_villages(SERVER, "2026-12-20", [
            village(11, 10, 10, 500, "Wolf"),
            village(12, 11, 10, 500, "Wolf"),
            village(13, 12, 10, 500, "Wolf"),
            village(21, 50, 50, 600, "Bear"),
            village(22, 51, 50, 600, "Bear"),
            village(31, 70, 70, 700, "Quiet"),
            village(41, -65, 97, 1, "Natars"),
            village(42, 89, 121, 1, "Natars"),
        ])
        self.lists = [
            flist(1, "auto-dead-probe", 100),
            flist(2, "auto-dead-1-10", 100),
            flist(3, "dead", 200),
            flist(4, "fat", 200),
            flist(5, "oasis-1", 200),
            flist(6, "wood-crop", 300),
            flist(7, "brick-iron", 300),
        ]
        self.ui = FakeUI()
        self.sent: list[str] = []
        patches = [
            mock.patch("travian.modules.farm_list.deactivate_slot", self.ui.deactivate),
            mock.patch("travian.modules.farm_list.open_farm_lists", lambda page, fresh=False: None),
            mock.patch("travian.modules.manual_farm_optimizer._scroll_slot_into_dom", lambda *a, **k: True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def sender(self, text):
        self.sent.append(text)
        return {"message_id": len(self.sent)}

    def run_pause(self, slots, now=None, dry_run=False):
        return pp.run_player_troop_pause(
            object(), self.store, SERVER, farm_lists=self.lists, slots=slots,
            own_player_ids={1632}, dry_run=dry_run, now=now, sender=self.sender,
        )

    def locks(self):
        return pp.active_player_locks(self.store, SERVER)


def wolf_rows_everywhere():
    """Wolf villages spread across auto-dead-* and manual lists, plus an oasis row."""
    return [
        slot(1, 101, 10, 10),               # trigger village on auto-dead-probe
        slot(2, 102, 11, 10),               # sibling on auto-dead-1-10
        slot(3, 103, 12, 10),               # sibling on manual dead
        slot(4, 104, 11, 10),               # sibling on manual fat
        slot(5, 105, 12, 10, oasis=True),   # oasis list: never touched
        slot(3, 106, 50, 50),               # Bear (not triggered)
        slot(4, 107, 70, 70),               # Quiet (not triggered)
    ]


class ScoutDefenderTriggerTests(PlayerPauseTestBase):
    def test_scout_defenders_pause_all_player_villages_and_alert_once(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", scout_sent=1, has_defenders=True,
                                       defenders={"t1": 30}, report_id="r-def-1")
        res = self.run_pause(wolf_rows_everywhere())
        self.assertEqual(res["paused"], 4)
        self.assertEqual(sorted(self.ui.calls), [(1, 101), (2, 102), (3, 103), (4, 104)])
        self.assertNotIn((5, 105), self.ui.calls)
        self.assertIn(500, self.locks())
        self.assertNotIn(600, self.locks())
        self.assertEqual(len(self.sent), 1)
        msg = self.sent[0]
        self.assertIn("Wolf", msg)
        self.assertIn("ID 500", msg)
        self.assertIn("(10|10)", msg)
        self.assertIn("偵查發現防兵", msg)
        self.assertIn("dead（村 200）：(12|10)", msg)
        self.assertIn("auto-dead-1-10", msg)

    def test_scout_wipeout_counts_as_defender_trigger(self):
        self.store.record_scout_report(SERVER, 12, scout_type="failed", scout_sent=1, scout_lost=1, report_id="r-lost-1")
        res = self.run_pause(wolf_rows_everywhere())
        self.assertEqual(res["paused"], 4)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("偵察兵全滅", self.sent[0])


class SwordTriggerTests(PlayerPauseTestBase):
    def test_yellow_sword_in_raid_history_pauses_player_everywhere(self):
        self.store.record_raid(SERVER, 21, sword_color="yellow", farm_list_name="auto-dead-probe", haul_total=0)
        slots = [
            slot(1, 201, 50, 50, active=False, icon="2"),
            slot(2, 202, 51, 50),
            slot(3, 203, 51, 50),
            slot(6, 204, 51, 50, oasis=True),
            slot(3, 205, 10, 10),
        ]
        res = self.run_pause(slots)
        self.assertEqual(res["paused"], 2)
        self.assertEqual(sorted(self.ui.calls), [(2, 202), (3, 203)])
        self.assertIn(600, self.locks())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Bear", self.sent[0])
        self.assertIn("紅黃劍或掉兵", self.sent[0])

    def test_live_red_icon_on_manual_list_pauses_player_everywhere(self):
        slots = [
            slot(3, 301, 10, 10, active=False, icon="3"),   # red sword on manual dead, already off
            slot(1, 302, 11, 10),
            slot(4, 303, 12, 10),
            slot(7, 304, 12, 10, oasis=True),
        ]
        res = self.run_pause(slots)
        self.assertEqual(res["paused"], 2)
        self.assertEqual(sorted(self.ui.calls), [(1, 302), (4, 303)])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("(10|10)", self.sent[0])


class LockoutPersistenceTests(PlayerPauseTestBase):
    def test_lockout_blocks_reenable_in_later_cycles_and_lists_locked_coords(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.ui.calls.clear()
        # Next cycle: something re-enabled a sibling village of Wolf -> paused again.
        slots = [slot(3, 103, 12, 10, active=True), slot(3, 106, 50, 50)]
        res = self.run_pause(slots, now=5000.0)
        self.assertEqual(res["paused"], 1)
        self.assertEqual(self.ui.calls, [(3, 103)])
        coords = pp.locked_player_coords(self.store, SERVER)
        self.assertTrue({(10, 10), (11, 10), (12, 10)} <= coords)
        self.assertNotIn((50, 50), coords)

    def test_clear_player_lock_releases_lockout(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.assertEqual(pp.clear_player_lock(self.store, SERVER, 500, now=2000.0), 1)
        self.assertNotIn(500, self.locks())
        self.assertNotIn((12, 10), pp.locked_player_coords(self.store, SERVER))

    def test_sync_filter_drops_add_move_and_activating_update_for_locked_coords(self):
        from travian.modules.dead_farm_sync import TieredSlotAction

        def act(action, x, y, active=True):
            return TieredSlotAction(action=action, village_id=1, x=x, y=y, from_list=None,
                                    to_list="auto-dead-probe", unit="t5", troops=5, active=active,
                                    efficiency_ratio=None, reason="t")

        locked = {(11, 10), (12, 10)}
        actions = [act("add", 11, 10), act("move", 12, 10), act("update_troops", 11, 10),
                   act("update_troops", 12, 10, active=False), act("deactivate", 11, 10), act("add", 50, 50)]
        kept, blocked = pp.filter_locked_sync_actions(actions, locked)
        self.assertEqual([(a.action, a.x) for a in kept],
                         [("update_troops", 12), ("deactivate", 11), ("add", 50)])
        self.assertEqual(len(blocked), 3)


class AlertDedupeTests(PlayerPauseTestBase):
    def test_same_incident_does_not_resend_alert(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.assertEqual(len(self.sent), 1)
        for t in (2000.0, 3000.0, 4000.0):
            self.run_pause([slot(3, 106, 50, 50)], now=t)
        self.assertEqual(len(self.sent), 1)

    def test_new_incident_for_already_notified_player_without_new_pause_is_silent(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.assertEqual(len(self.sent), 1)
        # Later a different village of Wolf shows a yellow sword: new incident, but the player
        # was already alerted and no active row needs pausing -> no duplicate Telegram alert.
        self.store.record_raid(SERVER, 13, sword_color="yellow", farm_list_name="dead", raided_at=6000.0)
        res = self.run_pause([slot(3, 106, 50, 50)], now=6000.0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(res.get("alerts_deduped"), 1)
        with self.store._connect() as conn:
            st = conn.execute(
                "SELECT notify_status FROM player_troop_lockouts WHERE trigger_village_id = 13"
            ).fetchone()[0]
        self.assertEqual(st, "already_notified_player")

    def test_new_incident_for_notified_player_alerts_when_rows_paused_again(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.assertEqual(len(self.sent), 1)
        # A Wolf row became active again and is paused now -> alert is still sent.
        self.store.record_raid(SERVER, 13, sword_color="yellow", farm_list_name="dead", raided_at=6000.0)
        self.run_pause([slot(3, 103, 12, 10, active=True), slot(3, 106, 50, 50)], now=6000.0)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("(12|10)", self.sent[1])

    def test_backfill_without_active_rows_is_silent_but_alerts_if_rows_reappear(self):
        self.store.record_raid(SERVER, 21, sword_color="red", farm_list_name="dead")
        res = self.run_pause([slot(3, 203, 51, 50, active=False)], now=1000.0)
        self.assertEqual(res["paused"], 0)
        self.assertEqual(self.sent, [])
        self.run_pause([slot(3, 203, 51, 50, active=True)], now=2000.0)
        self.assertEqual(len(self.sent), 1)

    def test_failed_send_is_retried_next_cycle(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")

        def boom(text):
            raise RuntimeError("network")

        pp.run_player_troop_pause(object(), self.store, SERVER, farm_lists=self.lists,
                                  slots=wolf_rows_everywhere(), now=1000.0, sender=boom)
        self.run_pause([slot(3, 106, 50, 50)], now=2000.0)
        self.assertEqual(len(self.sent), 1)


class OasisAndNatureSafetyTests(PlayerPauseTestBase):
    def test_oasis_lists_never_touched(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        slots = [
            slot(5, 501, 11, 10, oasis=True),
            slot(6, 502, 12, 10, oasis=True),
            slot(7, 503, 12, 10, oasis=True),
        ]
        res = self.run_pause(slots)
        self.assertEqual(res["paused"], 0)
        self.assertEqual(self.ui.calls, [])
        for name in ("oasis-1", "oasis-wood-crop", "wood-crop", "brick-iron", "oasis-iron-brick"):
            self.assertTrue(pp.is_oasis_farm_list(flist(9, name), []), name)

    def test_oasis_red_icon_does_not_trigger_player_lock(self):
        slots = [slot(5, 501, 50, 50, active=False, icon="3", oasis=True)]
        self.run_pause(slots)
        self.assertNotIn(600, self.locks())

    def test_natars_are_not_locked_player_wide(self):
        slots = [slot(3, 601, -65, 97, active=False, icon="2"), slot(3, 602, 89, 121)]
        res = self.run_pause(slots)
        self.assertNotIn(1, self.locks())
        self.assertEqual(res["paused"], 0)
        self.assertEqual(self.sent, [])

    def test_dry_run_changes_nothing(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        res = self.run_pause(wolf_rows_everywhere(), dry_run=True)
        self.assertEqual(res["active_rows_found"], 4)
        self.assertEqual(self.ui.calls, [])
        self.assertEqual(self.sent, [])


class T41AlertAccuracyTests(PlayerPauseTestBase):
    def _insert_prior(self, pid, name, vid, x, y, reason, status, locked_at=1000.0):
        pp.ensure_player_lock_schema(self.store)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO player_troop_lockouts (server, player_id, player_name, trigger_village_id, trigger_x, trigger_y, "
                "reason, incident_key, locked_at, notified_at, notify_status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (SERVER, pid, name, vid, x, y, reason, f"prior:{pid}:{vid}:{status}", locked_at,
                 locked_at if status else None, status),
            )

    def _status(self, key_like):
        with self.store._connect() as conn:
            return conn.execute(
                "SELECT notify_status FROM player_troop_lockouts WHERE incident_key LIKE ? ORDER BY id DESC",
                (key_like,),
            ).fetchone()[0]

    def test_prior_silent_backfill_player_is_not_realerted_by_late_scout_losses(self):
        # TLJ / QuemSera / DeadTheKidD / ivi pattern: locked + silently backfilled at 00:14, then a
        # pre-fix scout landed later and produced a new incident with paused=0.
        self._insert_prior(500, "Wolf", 11, 10, 10, "scout_losses", "silent_backfill_no_active_rows")
        self.store.record_scout_report(SERVER, 12, scout_type="failed", scout_sent=1, scout_lost=1,
                                       report_id="late-1")
        self.run_pause([slot(3, 106, 50, 50)], now=6000.0)
        self.assertEqual(self.sent, [])
        self.assertIn(500, self.locks())

    def test_prior_already_notified_marker_counts_as_handled(self):
        self._insert_prior(500, "Wolf", 11, 10, 10, "scout_losses", "already_notified_player")
        self.store.record_raid(SERVER, 13, sword_color="yellow", farm_list_name="dead", raided_at=6000.0)
        self.run_pause([slot(3, 106, 50, 50)], now=6000.0)
        self.assertEqual(self.sent, [])

    def test_brand_new_candidate_scout_losses_without_active_rows_is_silent(self):
        # An unrelated earlier lock exists so this is not the first backfill.
        self._insert_prior(600, "Bear", 21, 50, 50, "scout_losses", "sent")
        self.store.record_scout_report(SERVER, 12, scout_type="failed", scout_sent=1, scout_lost=1,
                                       report_id="jay-like")
        self.run_pause([slot(3, 106, 70, 70)], now=6000.0)
        self.assertEqual(self.sent, [])
        self.assertIn(500, self.locks())
        self.assertEqual(self._status("%"), "silent_no_active_rows")
        # Still silent on the next cycle.
        self.run_pause([slot(3, 106, 70, 70)], now=7000.0)
        self.assertEqual(self.sent, [])

    def test_brand_new_scout_defenders_without_active_rows_alerts_with_accurate_title(self):
        self._insert_prior(600, "Bear", 21, 50, 50, "scout_losses", "sent")
        self.store.record_scout_report(SERVER, 11, scout_type="defense", scout_sent=1, has_defenders=True,
                                       report_id="def-new")
        self.run_pause([slot(3, 106, 70, 70)], now=6000.0)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("⚠️ 目標偵測到防兵（已鎖定，無啟用羊單列）"))
        self.assertNotIn("玩家全村暫停", self.sent[0])
        self.assertIn("Wolf", self.sent[0])

    def test_paused_rows_keep_full_pause_title(self):
        self.store.record_scout_report(SERVER, 11, scout_type="defense", has_defenders=True, report_id="r1")
        self.run_pause(wolf_rows_everywhere(), now=1000.0)
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].startswith("⚠️ 玩家全村暫停"))


class T43PassiveDefenseYellowSwordTests(PlayerPauseTestBase):
    def _setup_kshi_4_29(self):
        # Source village 1 (Teuton, tribe_id=2) attacking target village 11 (Egyptian, tribe_id=6, wall_level=8)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots (server, snapshot_date, field_id, x, y, tribe_id, village_id, "
                "village_name, player_id, player_name, alliance_id, alliance_name, population) "
                "VALUES (?, '2026-12-20', 9001, 0, 0, 2, 100, '11-Teuton-2C', 999, 'Own', 19, 'ASI', 500)",
                (SERVER,),
            )
            conn.execute(
                "UPDATE village_snapshots SET tribe_id = 6 WHERE server = ? AND village_id = 11",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO dead_farm_targets (server, village_id, x, y, tribe_id, village_name, player_id, "
                "player_name, population, state, wall_level, residence_level, updated_at) "
                "VALUES (?, 11, 10, 10, 6, 'Kshi', 500, 'Wolf', 278, 'scouted_ready', 8, 0, 1000.0)",
                (SERVER,),
            )

    def test_passive_wall_undersized_live_yellow_sword_does_not_lock_player(self):
        self._setup_kshi_4_29()
        # t1=4 Clubswingers against lv8 Egyptian Stone Wall is below the zero-loss floor
        sl = slot(1, 101, 10, 10, active=True, icon="2")
        sl["troops"] = {"t1": 4}
        res = self.run_pause([sl], now=2000.0)
        self.assertNotIn(500, self.locks())
        self.assertEqual(res["paused"], 0)
        self.assertEqual(self.sent, [])

    def test_passive_wall_undersized_raid_history_yellow_sword_does_not_lock_player(self):
        self._setup_kshi_4_29()
        self.store.record_raid(
            SERVER,
            11,
            farm_list_name="auto-dead-1-10",
            source_village_id=100,
            sent_troops={"t1": 4},
            sword_color="yellow",
            raided_at=1900.0,
        )
        res = self.run_pause([slot(3, 106, 50, 50)], now=2000.0)
        self.assertNotIn(500, self.locks())
        self.assertEqual(self.sent, [])

    def test_passive_wall_adequate_wave_yellow_sword_still_locks_player(self):
        self._setup_kshi_4_29()
        # Adequate wave (t1=200) taking a yellow sword implies actual defenders -> must lock & alert
        sl = slot(1, 101, 10, 10, active=True, icon="2")
        sl["troops"] = {"t1": 200}
        res = self.run_pause([sl], now=2000.0)
        self.assertIn(500, self.locks())
        self.assertEqual(res["paused"], 1)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()

