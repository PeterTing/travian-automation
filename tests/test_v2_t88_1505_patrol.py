"""15:06 CST 2026-12-31 patrol case: Start all readback must see per-list unsent rows.

v1 click_start_all_farm_lists_ui returns per_list entries shaped
{"raids_sent", "targets_total", "errors_count", ...}. GamePort used to read only "sent",
so every real press summed to 0 sent (false mismatch) and 09-3C #2210 sent=0/60 and
#763 sent=24/52 were never surfaced.
"""
from __future__ import annotations

import unittest

from travian.v2.game_port import GamePort


V1_PAYLOAD_1506 = {
    "2210": {"raids_sent": 0, "targets_total": 60, "errors_count": 60, "ok": False},
    "763": {"raids_sent": 24, "targets_total": 52, "errors_count": 28, "ok": True},
    "898": {"raids_sent": 82, "targets_total": 82, "errors_count": 0, "ok": True},
}


class TestStartAllReadback1506(unittest.TestCase):
    def setUp(self) -> None:
        self.port = GamePort(page=object(), shadow_mode=True, server="rog.x1.asia.travian.com")

    def test_v1_payload_shape_counts_sent_and_reports_unsent_lists(self) -> None:
        rb = self.port.read_start_all_verification(V1_PAYLOAD_1506)
        self.assertTrue(rb["verified"])
        self.assertEqual(rb["total_sent"], 106)
        self.assertEqual(rb["total_refused"], 88)
        self.assertEqual(rb["unsent_lists"], {"2210": {"sent": 0, "total": 60}, "763": {"sent": 24, "total": 52}})

    def test_fake_payload_shape_still_supported(self) -> None:
        rb = self.port.read_start_all_verification({"a": {"sent": 3, "refused": 1}, "b": {"sent": 2}})
        self.assertTrue(rb["verified"])
        self.assertEqual(rb["total_sent"], 5)
        self.assertEqual(rb["unsent_lists"], {"a": {"sent": 3, "total": 4}})

    def test_all_lists_zero_sent_is_mismatch(self) -> None:
        rb = self.port.read_start_all_verification({"2210": {"raids_sent": 0, "targets_total": 60}})
        self.assertFalse(rb["verified"])
        self.assertEqual(rb["unsent_lists"], {"2210": {"sent": 0, "total": 60}})


if __name__ == "__main__":
    unittest.main()
