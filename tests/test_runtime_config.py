"""Unit tests for unified runtime_config registry and Telegram config commands/callbacks."""

from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from travian.modules.runtime_config import (
    PARAM_SPECS,
    default_params_block,
    get_param,
    handle_config_command,
    handle_params_callback,
    parse_efficiency_buckets,
    set_param_in_config,
)


def _load_real_store_with_temp_path(tmp_dir: str):
    """Load real travian/store.py into an isolated module using a temp bot_config.json."""
    store_file = Path(__file__).resolve().parent.parent / "travian" / "store.py"
    spec = importlib.util.spec_from_file_location("_isolated_travian_store", store_file)
    module = importlib.util.module_from_spec(spec)
    tmp_path = Path(tmp_dir) / "bot_config.json"
    with mock.patch("pathlib.Path.write_text"), mock.patch("os.replace"):
        spec.loader.exec_module(module)
    module.PATH = tmp_path
    module._cache = module._merge({})
    module._write(module._cache)
    return module


def _fresh_config() -> dict:
    return {
        "allow_chat_ids": ["12345"],
        "automations": {
            "farm_list": {
                "enabled": False,
                "interval_min": 600,
                "interval_max": 900,
                "patrol": {"enabled": True, "count": 200},
            },
            "build": {
                "enabled": False,
                "interval_min": 60,
                "interval_max": 180,
                "preset": "settler",
                "watch_video": False,
                "use_inventory": False,
            },
            "adventure": {"enabled": False, "interval_min": 600, "interval_max": 900},
            "tasks": {
                "enabled": False,
                "daily_enabled": False,
                "interval_min": 600,
                "interval_max": 900,
            },
        },
        "params": default_params_block(),
        "notifications": {},
        "clocks": {},
        "conditions": {},
        "update_id": None,
    }


class RuntimeConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = _fresh_config()

    def test_all_specs_exist_with_defaults(self):
        for spec in PARAM_SPECS:
            self.assertEqual(get_param(self.cfg, spec.key), spec.default)

    def test_store_merge_preserves_existing_and_adds_params(self):
        with tempfile.TemporaryDirectory() as tmp:
            real_store = _load_real_store_with_temp_path(tmp)
            legacy = {
                "allow_chat_ids": ["12345"],
                "automations": {"farm_list": {"enabled": True, "interval_min": 500, "interval_max": 800}},
            }
            merged = real_store.resolve(legacy)
            self.assertEqual(merged["allow_chat_ids"], ["12345"])
            self.assertTrue(merged["automations"]["farm_list"]["enabled"])
            self.assertEqual(merged["params"]["dead_farm"]["inactive_days"], 3)
            self.assertEqual(merged["params"]["dead_farm"]["failed_list_name"], "auto-dead-failed")
            self.assertEqual(merged["params"]["dead_farm"]["haul_window_hours"], 24.0)

            # Atomic persistence via store.update keeps file valid JSON and never writes secrets.
            def mutate(cfg):
                set_param_in_config(cfg, "dead_farm.inactive_days", 4)

            real_store.update(mutate)
            saved = json.loads(real_store.PATH.read_text(encoding="utf-8"))
            self.assertEqual(saved["params"]["dead_farm"]["inactive_days"], 4)
            self.assertNotIn("TRAVIAN_PASSWORD", json.dumps(saved))

    def test_set_param_validates_types_bounds_and_cross_constraints(self):
        old, new = set_param_in_config(self.cfg, "dead_farm.enabled", "開")
        self.assertFalse(old)
        self.assertTrue(new)

        set_param_in_config(self.cfg, "dead_farm.excluded_alliances", "ALLY1, ALLY2 , ")
        self.assertEqual(get_param(self.cfg, "dead_farm.excluded_alliances"), "ALLY1,ALLY2")

        set_param_in_config(self.cfg, "dead_farm.excluded_alliances", "clear")
        self.assertEqual(get_param(self.cfg, "dead_farm.excluded_alliances"), "")

        with self.assertRaises(ValueError):
            set_param_in_config(self.cfg, "dead_farm.inactive_days", "1")
        with self.assertRaises(ValueError):
            set_param_in_config(self.cfg, "dead_farm.min_efficiency_ratio", "0.5")
        with self.assertRaises(ValueError):
            set_param_in_config(self.cfg, "farm.interval_min", "1000")
        with self.assertRaises(ValueError):
            set_param_in_config(self.cfg, "farm.send_earliest_sec", "645")
        with self.assertRaises(KeyError):
            set_param_in_config(self.cfg, "TRAVIAN_PASSWORD", "hacked")

    def test_efficiency_buckets_parser(self):
        self.assertEqual(
            parse_efficiency_buckets("1-10, 10-20, 20+"),
            [(1.0, 10.0), (10.0, 20.0), (20.0, None)],
        )
        for bad in ("", "10-5", "abc", "1-10,bad"):
            with self.assertRaises(ValueError):
                parse_efficiency_buckets(bad)


class TelegramConfigInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.state = _fresh_config()

    def _load(self):
        return copy.deepcopy(self.state)

    def _update(self, mutator):
        mutator(self.state)
        return copy.deepcopy(self.state)

    def test_commands_config_get_set_reset(self):
        overview = handle_config_command("/config", load_fn=self._load, update_fn=self._update)
        self.assertIsNotNone(overview)
        self.assertIn("參數設定總覽", overview["text"])

        cat = handle_config_command("/settings@travian_bot dead_farm", load_fn=self._load, update_fn=self._update)
        self.assertIn("dead_farm.inactive_days = 3", cat["text"])

        got = handle_config_command("/get dead_farm.failed_list_name", load_fn=self._load, update_fn=self._update)
        self.assertIn("auto-dead-failed", got["text"])

        updated = handle_config_command("/set dead_farm.inactive_days 5", load_fn=self._load, update_fn=self._update)
        self.assertIn("3 → 5", updated["text"])
        self.assertEqual(get_param(self.state, "dead_farm.inactive_days"), 5)

        bad = handle_config_command("/set dead_farm.inactive_days 999", load_fn=self._load, update_fn=self._update)
        self.assertIn("設定失敗", bad["text"])
        self.assertEqual(get_param(self.state, "dead_farm.inactive_days"), 5)

        reset = handle_config_command("/reset dead_farm.inactive_days", load_fn=self._load, update_fn=self._update)
        self.assertIn("5 → 3", reset["text"])
        self.assertEqual(get_param(self.state, "dead_farm.inactive_days"), 3)

        self.assertIsNone(handle_config_command("hello", load_fn=self._load, update_fn=self._update))

    def test_inline_callbacks_navigation_and_toggle(self):
        root = handle_params_callback("m:params", load_fn=self._load, update_fn=self._update)
        self.assertIsNotNone(root)
        self.assertIn("參數設定總覽", root["text"])

        cat = handle_params_callback("cfg:cat:dead_farm", load_fn=self._load, update_fn=self._update)
        self.assertIn("dead_farm.enabled = off", cat["text"])

        toggled = handle_params_callback("cfg:toggle:dead_farm.enabled", load_fn=self._load, update_fn=self._update)
        self.assertIn("dead_farm.enabled = on", toggled["text"])
        self.assertTrue(get_param(self.state, "dead_farm.enabled"))




class TestRuntimeConfigPhase2Wiring(unittest.TestCase):
    def setUp(self):
        from travian.modules import farm_rules, oasis_combat
        self._orig = {
            "send_earliest_sec": farm_rules.SEND_EARLIEST_SECONDS,
            "send_latest_sec": farm_rules.SEND_TARGET_LATEST_SECONDS,
            "send_hard_sec": farm_rules.SEND_HARD_SECONDS,
            "reopen_headroom": farm_rules.REOPEN_HEADROOM,
            "clear_steady_margin": farm_rules.CLEAR_STEADY_MARGIN,
            "stage2_max_loss_rate": oasis_combat.STAGE2_MAX_LOSS_RATE,
        }

    def tearDown(self):
        from travian.modules.farm_rules import apply_runtime_overrides
        apply_runtime_overrides(self._orig)

    def test_dead_farm_scout_and_raid_villages_config(self):
        from travian.modules.runtime_config import default_params_block, get_param, set_param_in_config

        cfg = {"params": default_params_block(), "automations": {}}
        set_param_in_config(cfg, "dead_farm.scout_villages", "12, 08")
        self.assertEqual(get_param(cfg, "dead_farm.scout_villages"), "12,08")

        set_param_in_config(cfg, "dead_farm.raid_villages", "08:12, 09:09")
        self.assertEqual(get_param(cfg, "dead_farm.raid_villages"), "08:12,09:09")

        set_param_in_config(cfg, "dead_farm.probe_min_raids", "3")
        self.assertEqual(get_param(cfg, "dead_farm.probe_min_raids"), 3)

        with self.assertRaises(ValueError):
            set_param_in_config(cfg, "dead_farm.raid_villages", ":12")

    def test_apply_runtime_overrides_wires_farm_rules_and_oasis_combat(self):
        from travian.modules import farm_rules, oasis_combat
        from travian.modules.runtime_config import default_params_block, runtime_farm_overrides, set_param_in_config

        cfg = {"params": default_params_block(), "automations": {}}
        set_param_in_config(cfg, "farm.reopen_headroom", "0.025")
        set_param_in_config(cfg, "farm.stage2_max_loss_rate", "0.25")
        overrides = runtime_farm_overrides(cfg)
        farm_rules.apply_runtime_overrides(overrides)

        self.assertAlmostEqual(farm_rules.REOPEN_HEADROOM, 0.025)
        self.assertAlmostEqual(oasis_combat.STAGE2_MAX_LOSS_RATE, 0.25)


if __name__ == "__main__":
    unittest.main()

