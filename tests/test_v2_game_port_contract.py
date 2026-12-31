"""Contract tests proving GamePort and FakeGamePage satisfy identical GamePageAdapter semantics,
hard shadow_mode write-blocking, 12:22 read+write intent/outcome logging, and v2_shadow entry point.
"""
from __future__ import annotations

import inspect
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from scripts.v2_shadow import run_shadow_cycles
from tests.fake_game_page import FakeGamePage
from travian.v2.action_log import ActionLogger, ActionVerifier, load_jsonl_records
from travian.v2.game_port import GamePort, ShadowModeWriteError, V1Primitives
from travian.v2.models import TargetRecord, VillageState
from travian.v2.write_gateway import GamePageAdapter, WriteGateway

LIVE_SNAPSHOT = Path("/tmp/v2_live_snapshot.json")

PROTOCOL_METHODS = (
    "read_slot_by_xy",
    "set_slot_active",
    "edit_slot_troops",
    "move_slot",
    "add_slot",
    "delete_slot",
    "set_only_losses",
    "read_only_losses",
    "press_start_all",
    "send_scout",
    "send_demolish",
    "send_clearing",
)


def _make_game_port_over_fake(fake: FakeGamePage, *, shadow_mode: bool, logger: ActionLogger) -> GamePort:
    """Wire GamePort's V1Primitives to a FakeGamePage so the exact same scenarios run on both."""
    list_id_by_name: dict[str, int] = {}
    name_by_list_id: dict[int, str] = {}

    def _lid(name: str) -> int:
        if name not in list_id_by_name:
            lid = 1000 + len(list_id_by_name)
            list_id_by_name[name] = lid
            name_by_list_id[lid] = name
        return list_id_by_name[name]

    def _list_farm_lists(_page):
        out = []
        for lname, rows in fake.lists.items():
            lid = _lid(lname)
            out.append(
                {
                    "list_id": lid,
                    "village_id": 16572,
                    "name": lname,
                    "only_losses": fake.only_losses.get(lname, False),
                    "slots": [
                        {
                            "slot_id": r["slot_id"],
                            "x": int(r["xy"].split("|")[0]),
                            "y": int(r["xy"].split("|")[1]),
                            "troops": dict(r["troops"]),
                            "active": bool(r["active"]),
                        }
                        for r in rows
                    ],
                }
            )
        return out

    def _open_menu_click(_page, lid, slot_id, entry):
        lname = name_by_list_id[lid]
        if entry == "activate":
            return fake.set_slot_active(lname, slot_id, True)
        if entry == "deactivate":
            return fake.set_slot_active(lname, slot_id, False)
        if entry == "delete":
            return fake.delete_slot(lname, slot_id)
        return False

    def _edit_troops(_page, lid, slot_id, *, target_map):
        return fake.edit_slot_troops(name_by_list_id[lid], slot_id, target_map), "ok"

    def _move(_page, src_id, slot_id, dst_id):
        return fake.move_slot(name_by_list_id[src_id], slot_id, name_by_list_id[dst_id]), "ok"

    def _only_losses(_page, lid):
        return fake.set_only_losses(name_by_list_id[lid], True)

    def _troop_snap(_page):
        return SimpleNamespace(
            total={16572: {"t5": 5000}},
            home={16572: {"t5": 4000}},
            tribes={16572: 1},
            names={16572: "10-Roman-3C"},
            coords={16572: (0, 0)},
        )

    prims = V1Primitives(
        open_farm_lists=lambda _p, fresh=False: None,
        list_farm_lists=_list_farm_lists,
        read_ownership_notice=lambda _p: "Ownership changed: (88|78)",
        parse_ownership_notice=lambda txt: [{"xy": "88|78", "raw": txt}] if "88|78" in txt else [],
        fetch_troop_snapshot=_troop_snap,
        fetch_report_html=lambda _p, _srv, rid: f"<html>defender:{rid}</html>",
        parse_report_defender=lambda html: {"owner": "Natars"} if "defender:" in html else None,
        edit_slot_troops_ui=_edit_troops,
        move_slot_via_edit=_move,
        open_slot_context_menu_and_click=_open_menu_click,
        click_start_all_farm_lists_ui=lambda _p: fake.press_start_all(),
        send_scout_wave=lambda _p, **kw: {"ok": fake.send_scout(kw["source_village_id"], f"{kw['target_x']}|{kw['target_y']}", kw["mode"])},
        send_catapult_attack=lambda _p, plan, **kw: {"ok": fake.send_demolish(plan.source_village_id, f"{plan.target_x}|{plan.target_y}", plan.target_building, plan.ram_count, plan.catapult_count)},
        send_clear=lambda _p, **kw: {"ok": fake.send_clearing(kw["village_id"], f"{kw['x']}|{kw['y']}", kw["need"])},
        enable_only_losses_ui=_only_losses,
    )
    return GamePort(page=object(), shadow_mode=shadow_mode, action_logger=logger, primitives=prims, server="rog.x1.asia.travian.com")


class TestGamePortContractAndShadowSafety(unittest.TestCase):
    def test_game_port_and_fake_page_match_protocol_signatures(self):
        for mname in PROTOCOL_METHODS:
            self.assertTrue(hasattr(GamePageAdapter, mname), f"Protocol missing {mname}")
            self.assertTrue(hasattr(FakeGamePage, mname), f"FakeGamePage missing {mname}")
            self.assertTrue(hasattr(GamePort, mname), f"GamePort missing {mname}")
            sig_proto = list(inspect.signature(getattr(GamePageAdapter, mname)).parameters.keys())
            sig_fake = list(inspect.signature(getattr(FakeGamePage, mname)).parameters.keys())
            sig_port = list(inspect.signature(getattr(GamePort, mname)).parameters.keys())
            self.assertEqual(sig_fake, sig_proto, f"FakeGamePage.{mname} signature mismatch")
            self.assertEqual(sig_port, sig_proto, f"GamePort.{mname} signature mismatch")

    def test_shared_scenario_suite_runs_identically_on_fake_and_game_port(self):
        for impl_name in ("FakeGamePage", "GamePort"):
            with self.subTest(impl=impl_name):
                fake = FakeGamePage()
                old_id = fake.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
                fake.seed_slot("v2-red-sword", "99|99", {"t5": 2}, active=False)
                logger = ActionLogger(cycle_id=f"contract-{impl_name}")
                adapter = fake if impl_name == "FakeGamePage" else _make_game_port_over_fake(fake, shadow_mode=False, logger=logger)
                gw = WriteGateway(adapter, action_logger=logger)
                v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 5000})

                # 1. Edit troops + readback
                r_edit = gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e50+", xy="10|10", troops={"t5": 8}, village=v)
                self.assertTrue(r_edit.ok)
                self.assertEqual(r_edit.verified_troops, {"t5": 8})

                # 2. onlyLosses
                r_ol = gw.set_only_losses("ListOrganizer", "v2-dead-e50+", True)
                self.assertTrue(r_ol.ok)

                # 3. Start all per-list counts
                r_sa = gw.press_start_all("Sender")
                self.assertTrue(r_sa.ok)
                self.assertEqual(r_sa.per_list_counts["v2-dead-e50+"]["sent"], 1)

                # 4. Atomic move (new slot_id + verified inactive)
                r_mv = gw.atomic_move_slot("ListOrganizer", src_list="v2-dead-e50+", dst_list="v2-red-sword", xy="10|10", require_inactive=True)
                self.assertTrue(r_mv.ok)
                self.assertNotEqual(r_mv.new_slot_id, old_id)
                self.assertFalse(r_mv.verified_active)

                # 5. Next-read ActionVerifier confirms 0 drifts
                drifts = ActionVerifier().verify_against_next_read(
                    logger.records,
                    fake.snapshot_by_list_xy(),
                    only_losses_by_list=fake.only_losses,
                )
                self.assertEqual(drifts, [])

    def test_shadow_mode_blocks_every_write_method_in_code(self):
        fake = FakeGamePage()
        fake.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
        logger = ActionLogger(cycle_id="shadow-guard")
        port = _make_game_port_over_fake(fake, shadow_mode=True, logger=logger)

        write_calls = [
            lambda: port.set_slot_active("v2-dead-e50+", 50001, False),
            lambda: port.edit_slot_troops("v2-dead-e50+", 50001, {"t5": 4}),
            lambda: port.move_slot("v2-dead-e50+", 50001, "v2-red-sword"),
            lambda: port.add_slot("v2-dead-e50+", "11|11", {"t5": 2}, False),
            lambda: port.delete_slot("v2-dead-e50+", 50001),
            lambda: port.set_only_losses("v2-dead-e50+", True),
            lambda: port.press_start_all(),
            lambda: port.send_scout(16572, "10|10", "defense"),
            lambda: port.send_demolish(16572, "10|10", "wall", 10, 0),
            lambda: port.send_clearing(16572, "10|10", {"t5": 10}),
        ]
        for fn in write_calls:
            with self.assertRaises(ShadowModeWriteError):
                fn()

        # ZERO mutations occurred on underlying fake page!
        self.assertEqual(fake.start_all_presses, 0)
        self.assertEqual(fake.scouts_sent, [])
        self.assertEqual(fake.demolishes_sent, [])
        self.assertEqual(fake.clearings_sent, [])
        self.assertTrue(fake.read_slot_by_xy("v2-dead-e50+", "10|10")["active"])
        # Every refused write logged BOTH intent and outcome(refused)
        intents = [r for r in logger.records if r.phase == "intent"]
        refused = [r for r in logger.records if r.phase == "outcome" and r.result == "refused"]
        self.assertEqual(len(intents), len(write_calls))
        self.assertEqual(len(refused), len(write_calls))

    def test_1222_read_logging_intent_and_outcome_for_all_reads(self):
        fake = FakeGamePage()
        fake.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
        logger = ActionLogger(cycle_id="read-log")
        port = _make_game_port_over_fake(fake, shadow_mode=True, logger=logger)

        slots = port.fetch_live_farm_lists(refresh=True)
        villages = port.fetch_live_villages()
        notices = port.read_ownership_changes()
        rep = port.read_report_defender("99999")
        sl = port.read_slot_by_xy("v2-dead-e50+", "10|10")
        ol = port.read_only_losses("v2-dead-e50+")

        self.assertEqual(len(slots), 1)
        self.assertIn(16572, villages)
        self.assertEqual(len(notices), 1)
        self.assertEqual(rep, {"owner": "Natars"})
        self.assertIsNotNone(sl)
        self.assertFalse(ol)

        # Every read action must have matching intent + outcome(ok) with Asia/Taipei +08:00 timestamp
        for action_name in (
            "read_farm_lists",
            "read_troop_snapshot",
            "read_ownership_banner",
            "read_report",
            "read_slot_by_xy",
            "read_only_losses",
        ):
            recs = [r for r in logger.records if r.action == action_name]
            self.assertTrue(any(r.phase == "intent" for r in recs), f"Missing intent for {action_name}")
            self.assertTrue(any(r.phase == "outcome" and r.result == "ok" for r in recs), f"Missing ok outcome for {action_name}")
            self.assertTrue(all(r.ts_taipei.endswith("+08:00") for r in recs))

    def test_v2_shadow_entry_point_with_game_port_and_live_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Run 2 shadow cycles via GamePort(shadow_mode=True)
            fake = FakeGamePage()
            fake.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
            port = _make_game_port_over_fake(fake, shadow_mode=True, logger=ActionLogger())
            res = run_shadow_cycles(cycles=2, interval_s=0.0, out_dir=Path(td) / "port", mode="same_unit", port=port)
            self.assertEqual(res["cycles_completed"], 2)
            self.assertEqual(fake.start_all_presses, 0)
            self.assertTrue(Path(res["jsonl_path"]).exists())
            self.assertTrue(Path(res["sqlite_path"]).exists())
            self.assertTrue(Path(res["decisions_path"]).exists())
            with closing(sqlite3.connect(res["sqlite_path"])) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM v2_actions").fetchone()[0]
            self.assertGreater(cnt, 0)
            j_recs = load_jsonl_records(res["jsonl_path"])
            self.assertEqual(len(j_recs), cnt)

            # 2. If live snapshot exists, run 1 offline shadow cycle on all 7 real villages
            if LIVE_SNAPSHOT.exists():
                res2 = run_shadow_cycles(
                    cycles=1, interval_s=0.0, out_dir=Path(td) / "live", mode="same_unit", snapshot_json=LIVE_SNAPSHOT
                )
                self.assertEqual(res2["cycles_completed"], 1)
                self.assertEqual(res2["cycles"][0]["villages_planned"], 7)
                # The saved live snapshot already contains non-111 oasis rows; only those may fail.
                for failure in res2["cycles"][0]["failures"]:
                    parts = str(failure.get("error") or "").split("; ")
                    self.assertTrue(parts and all(p.startswith("[oasis_troops_fixed_111]") for p in parts),
                                    str(failure.get("error"))[:1000])


if __name__ == "__main__":
    unittest.main()
