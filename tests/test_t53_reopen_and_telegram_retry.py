import http.client
import json
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from travian.modules import farm_rules, telegram
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_player_pause import (
    MAX_NOTIFY_ATTEMPTS,
    ensure_player_lock_schema,
    retry_failed_player_pause_alerts,
    run_player_troop_pause,
)


class SwordReopenHoldTests(unittest.TestCase):
    def test_manual_reopen_uses_current_slot_raid_at_over_stale_close_record(self):
        # Live T-53 case: closed record held old 12-21 05:49 report (1797803378);
        # while off, an in-flight wave landed at 12-21 11:38 (1797824307).
        # Reopening over 1797824307 must NOT be re-closed by 1797824307.
        key = "708:-90:68"
        state = farm_rules.normalize_rules({
            "closed": {
                key: {
                    "reason": "sword",
                    "at": 1797803388.0,
                    "color": "red",
                    "raid_at": "1797803378",
                    "seen_off": True,
                }
            }
        })
        reopened_slot = {
            "list_id": 708,
            "x": -90,
            "y": 68,
            "active": True,
            "icon": "3",
            "raid_at": "1797824307",
        }
        noted = farm_rules.note_manual_reopens([reopened_slot], state, now=1797947080.0)
        self.assertEqual(noted, [key])
        self.assertNotIn(key, state["closed"])
        self.assertEqual(state["reopened_red"][key]["raid_at"], "1797824307")
        self.assertEqual(farm_rules.farm_row_action(reopened_slot, state), "ok")

        # A genuinely newer red report closes it again.
        newer_slot = dict(reopened_slot, raid_at="1797999999")
        self.assertEqual(farm_rules.farm_row_action(newer_slot, state), "close")

    def test_manual_reopen_falls_back_to_record_raid_at_when_slot_blank(self):
        key = "708:-90:68"
        state = farm_rules.normalize_rules({
            "closed": {
                key: {
                    "reason": "sword",
                    "at": 1797803388.0,
                    "color": "red",
                    "raid_at": "1797803378",
                    "seen_off": True,
                }
            }
        })
        slot = {"list_id": 708, "x": -90, "y": 68, "active": True, "icon": "3", "raid_at": None}
        farm_rules.note_manual_reopens([slot], state, now=1797947080.0)
        self.assertEqual(state["reopened_red"][key]["raid_at"], "1797803378")

    def test_record_bot_sword_reopens_protects_without_prior_closed_seen_off(self):
        red_key = "708:-90:68"
        yel_key = "708:-91:69"
        state = farm_rules.normalize_rules({
            "closed": {
                red_key: {
                    "reason": "sword",
                    "at": 1797803388.0,
                    "color": "red",
                    "raid_at": "1797803378",
                    "seen_off": False,
                }
            }
        })
        reopened = [
            {"list_id": 708, "x": -90, "y": 68, "icon": "3", "raid_at": "1797824307"},
            {"list_id": 708, "x": -91, "y": 69, "icon": "2", "raid_at": "1797825000"},
        ]
        noted = farm_rules.record_bot_sword_reopens(state, reopened, now=1797947080.0)
        self.assertEqual(noted, [red_key, yel_key])
        self.assertNotIn(red_key, state["closed"])
        self.assertEqual(state["reopened_red"][red_key]["raid_at"], "1797824307")
        self.assertEqual(state["allow_yellow"][yel_key]["raid_at"], "1797825000")

        live_red = {"list_id": 708, "x": -90, "y": 68, "active": True, "icon": "3", "raid_at": "1797824307"}
        live_red_new = dict(live_red, raid_at="1797999999")
        live_yel_new = {"list_id": 708, "x": -91, "y": 69, "active": True, "icon": "2", "raid_at": "1797999999"}
        self.assertEqual(farm_rules.farm_row_action(live_red, state), "ok")
        self.assertEqual(farm_rules.farm_row_action(live_red_new, state), "close")
        self.assertEqual(farm_rules.farm_row_action(live_yel_new, state), "ok")


class ManualOptClearedSwordSummaryTests(unittest.TestCase):
    def test_apply_plan_records_cleared_sword_reopened_metadata(self):
        from travian.modules.manual_farm_optimizer import (
            ManualOptimizationPlan,
            ManualSlotAction,
            apply_manual_optimization_plan,
        )

        act = ManualSlotAction(
            action="activate",
            list_id=708,
            list_name="dead",
            village_id=17314,
            slot_id=76873,
            x=-90,
            y=68,
            unit="t1",
            from_troops=0,
            to_troops=73,
            reason="cleared_sword_reopen",
            detail="icon=3 wall=3",
        )
        plan = ManualOptimizationPlan(lists_inspected=1, active_rows_inspected=0, actions=[act])
        farm_lists = [{"id": 708, "name": "dead", "village_id": 17314}]
        slots = [{
            "list_id": 708,
            "slot_id": 76873,
            "x": -90,
            "y": 68,
            "active": False,
            "icon": "3",
            "raid_at": "1797824307",
            "troops": {"t1": 73},
            "target_name": "Dorf von Housetime",
        }]
        with mock.patch("travian.modules.farm_list.open_farm_lists"),              mock.patch("travian.modules.farm_list.activate_slot", return_value=True),              mock.patch("travian.modules.manual_farm_optimizer._scroll_slot_into_dom", return_value=True):
            res = apply_manual_optimization_plan(
                page=object(),
                plan=plan,
                farm_lists=farm_lists,
                slots=slots,
                dry_run=False,
            )
        self.assertEqual(res["activated"], 1)
        self.assertEqual(len(res["cleared_sword_reopened"]), 1)
        self.assertEqual(res["cleared_sword_reopened"][0]["list_id"], 708)
        self.assertEqual(res["cleared_sword_reopened"][0]["raid_at"], "1797824307")
        self.assertEqual(res["cleared_sword_reopened"][0]["icon"], "3")


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TelegramCallRetryTests(unittest.TestCase):
    def test_retries_transient_url_error_and_succeeds(self):
        sleeps = []
        calls = {"n": 0}

        def fake_urlopen(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError(ConnectionResetError(54, "Connection reset by peer"))
            if calls["n"] == 2:
                raise http.client.RemoteDisconnected("closed")
            return _FakeResponse({"ok": True, "result": {"message_id": 42, "chat": {"id": 1}}})

        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"}),              mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = telegram._call("sendMessage", {"text": "hi"}, retries=3, backoff=(0.5, 1.0), _sleep=sleeps.append)
        self.assertEqual(result["message_id"], 42)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_does_not_retry_http_4xx_or_timeout(self):
        http_err = urllib.error.HTTPError("https://example.invalid", 400, "Bad Request", None, None)
        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"}),              mock.patch("urllib.request.urlopen", side_effect=http_err) as m_open:
            with self.assertRaises(urllib.error.HTTPError):
                telegram._call("sendMessage", {"text": "hi"}, retries=3, _sleep=lambda _: None)
        self.assertEqual(m_open.call_count, 1)

        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"}),              mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")) as m_open2:
            with self.assertRaises(TimeoutError):
                telegram._call("sendMessage", {"text": "hi"}, retries=3, _sleep=lambda _: None)
        self.assertEqual(m_open2.call_count, 1)

    def test_raises_after_exhausting_retries(self):
        err = urllib.error.URLError(ConnectionResetError(54, "reset"))
        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"}),              mock.patch("urllib.request.urlopen", side_effect=err) as m_open:
            with self.assertRaises(urllib.error.URLError):
                telegram._call("sendMessage", {"text": "hi"}, retries=3, backoff=(0.0, 0.0), _sleep=lambda _: None)
        self.assertEqual(m_open.call_count, 3)


class PlayerPauseAlertRetryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead.sqlite3"
        self.store = DeadFarmStore(self.db_path)
        self.server = "https://rog.x1.asia.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_legacy_schema_with_error(self):
        with self.store._connect() as conn:
            conn.execute("""
                CREATE TABLE player_troop_lockouts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server TEXT NOT NULL,
                    player_id INTEGER NOT NULL,
                    player_name TEXT NOT NULL DEFAULT '',
                    trigger_village_id INTEGER,
                    trigger_x INTEGER,
                    trigger_y INTEGER,
                    reason TEXT NOT NULL,
                    incident_key TEXT NOT NULL,
                    evidence_at REAL,
                    locked_at REAL NOT NULL,
                    notified_at REAL,
                    notify_status TEXT,
                    paused_json TEXT NOT NULL DEFAULT '[]',
                    cleared_at REAL,
                    cleared_by TEXT,
                    UNIQUE(server, incident_key)
                )
            """)
            conn.execute(
                "INSERT INTO player_troop_lockouts "
                "(server, player_id, player_name, trigger_village_id, trigger_x, trigger_y, reason, incident_key, evidence_at, locked_at, notify_status) "
                "VALUES (?, 129, 'Housetime', 7108, -90, 68, 'sword_loss', 'p129:v7108:sword', 1797824307.0, 1797948495.0, 'error:URLError')",
                (self.server,),
            )

    def test_migrates_legacy_schema_and_retries_to_sent(self):
        self._seed_legacy_schema_with_error()
        sent = []
        res = retry_failed_player_pause_alerts(self.store, self.server, now=1797950000.0, sender=sent.append)
        self.assertEqual(res["alerts_sent"], 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("Housetime", sent[0])
        self.assertIn("(-90|68)", sent[0])
        self.assertIn("紅黃劍或掉兵", sent[0])

        with self.store._connect() as conn:
            row = conn.execute(
                "SELECT notify_status, notified_at, notify_attempts, notify_next_retry_at FROM player_troop_lockouts WHERE player_id=129"
            ).fetchone()
        self.assertEqual(row[0], "sent")
        self.assertIsNotNone(row[1])
        self.assertEqual(row[2], 1)
        self.assertIsNone(row[3])

        # Second call sends nothing.
        res2 = retry_failed_player_pause_alerts(self.store, self.server, now=1797950100.0, sender=sent.append)
        self.assertEqual(res2["alerts_sent"], 0)
        self.assertEqual(len(sent), 1)

    def test_backoff_and_exhaustion_bound(self):
        self._seed_legacy_schema_with_error()

        def always_fail(text):
            raise urllib.error.URLError("down")

        now = 1000.0
        for expected_attempt in range(1, MAX_NOTIFY_ATTEMPTS + 1):
            res = retry_failed_player_pause_alerts(self.store, self.server, now=now, sender=always_fail)
            self.assertEqual(res["alert_errors"], 1)
            with self.store._connect() as conn:
                st, att, nxt = conn.execute(
                    "SELECT notify_status, notify_attempts, notify_next_retry_at FROM player_troop_lockouts WHERE player_id=129"
                ).fetchone()
            self.assertEqual(att, expected_attempt)
            if expected_attempt < MAX_NOTIFY_ATTEMPTS:
                self.assertEqual(st, "error:URLError")
                self.assertGreater(nxt, now)
                # Before backoff expires: skipped (no duplicate attempt).
                skip = retry_failed_player_pause_alerts(self.store, self.server, now=now + 10.0, sender=always_fail)
                self.assertEqual(skip["due"], 0)
                now = nxt
            else:
                self.assertEqual(st, "error_exhausted:URLError")
                self.assertIsNone(nxt)

        # After exhaustion, never retried again.
        done = retry_failed_player_pause_alerts(self.store, self.server, now=now + 99999.0, sender=always_fail)
        self.assertEqual(done["due"], 0)

    def test_suppresses_retry_when_another_incident_already_notified(self):
        self._seed_legacy_schema_with_error()
        ensure_player_lock_schema(self.store)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO player_troop_lockouts "
                "(server, player_id, player_name, trigger_village_id, trigger_x, trigger_y, reason, incident_key, evidence_at, locked_at, notified_at, notify_status) "
                "VALUES (?, 129, 'Housetime', 7109, -89, 68, 'scout_defenders', 'p129:v7109:scout:1', 1797949000.0, 1797949000.0, 1797949005.0, 'sent')",
                (self.server,),
            )
        sent = []
        res = retry_failed_player_pause_alerts(self.store, self.server, now=1797950000.0, sender=sent.append)
        self.assertEqual(res["alerts_sent"], 0)
        self.assertEqual(res["alerts_deduped"], 1)
        self.assertEqual(sent, [])
        with self.store._connect() as conn:
            st = conn.execute(
                "SELECT notify_status FROM player_troop_lockouts WHERE incident_key='p129:v7108:sword'"
            ).fetchone()[0]
        self.assertEqual(st, "already_notified_player")

    def test_run_player_troop_pause_does_not_overwrite_waiting_error_with_silent_backfill(self):
        self._seed_legacy_schema_with_error()
        ensure_player_lock_schema(self.store)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE player_troop_lockouts SET notify_attempts=1, notify_next_retry_at=2000.0 WHERE player_id=129"
            )
        sent = []
        run_player_troop_pause(
            page=None,
            store=self.store,
            server=self.server,
            farm_lists=[],
            slots=[],
            now=1500.0,
            sender=sent.append,
        )
        self.assertEqual(sent, [])
        with self.store._connect() as conn:
            st = conn.execute(
                "SELECT notify_status FROM player_troop_lockouts WHERE player_id=129"
            ).fetchone()[0]
        self.assertEqual(st, "error:URLError")


if __name__ == "__main__":
    unittest.main()
