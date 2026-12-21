"""Regression tests: every farm list (oasis, manual non-oasis, auto-dead-*) gets 'report only on losses'."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from travian.automations import dead_farm


FARM_LISTS = [
    {"id": 1, "name": "auto-dead-probe", "only_losses": False},
    {"id": 2, "name": "auto-dead-1-10", "only_losses": True},
    {"id": 3, "name": "dead", "only_losses": False},
    {"id": 4, "name": "oasis-1", "only_losses": False},
    {"id": 5, "name": "scout", "only_losses": False},
    {"id": 6, "name": "next target", "only_losses": False},
    {"id": 7, "name": "觀察", "only_losses": False},
    {"id": 8, "name": "oasis", "only_losses": False},
    {"id": 9, "name": "oasis-wood-crop", "only_losses": True},
    {"id": 10, "name": "", "only_losses": False},
]


class AllListsOnlyLossesTests(unittest.TestCase):
    def _run(self, **kwargs):
        called: list[tuple[int, str, bool]] = []

        def fake_enable(_page, lid, lname, list_prefix="auto-dead", managed_only=True):
            if managed_only and not dead_farm.is_managed_dead_farm_list(lname, prefix=list_prefix):
                return False
            called.append((lid, lname, managed_only))
            return True

        with patch("travian.modules.farm_list.open_farm_lists", return_value=None), patch.object(
            dead_farm, "_enable_only_losses_on_managed_list_ui", side_effect=fake_enable
        ):
            res = dead_farm.ensure_managed_lists_only_losses(MagicMock(), FARM_LISTS, **kwargs)
        return res, called

    def test_default_updates_every_list_with_only_losses_false(self):
        res, called = self._run()
        self.assertEqual(res["errors"], [])
        self.assertEqual([c[0] for c in called], [1, 3, 4, 5, 6, 7, 8, 10])
        self.assertEqual(res["updated"], 8)
        self.assertTrue(all(c[2] is False for c in called))

    def test_managed_only_keeps_legacy_scope(self):
        res, called = self._run(managed_only=True)
        self.assertEqual([c[0] for c in called], [1])
        self.assertEqual(res["updated"], 1)

    def test_ui_helper_allows_non_managed_only_when_not_managed_only(self):
        self.assertFalse(dead_farm._enable_only_losses_on_managed_list_ui(None, 3, "dead"))


if __name__ == "__main__":
    unittest.main()
