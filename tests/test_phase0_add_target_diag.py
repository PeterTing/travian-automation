"""Phase 0: add-target diagnostics must capture modal/error text BEFORE any reload."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest.mock import patch

from travian.automations import dead_farm
from travian.automations.add_target_diag import redact, redact_url


class _Loc:
    def __init__(self, page, sel):
        self.page = page
        self.sel = sel

    @property
    def first(self):
        return self

    def locator(self, sel):
        return _Loc(self.page, sel)

    def count(self):
        if 'input[name="x"]' in self.sel or 'input[name="y"]' in self.sel or "button" in self.sel:
            return 1
        if 'select[name="listId"]' in self.sel:
            return 1
        if "td.addTarget" in self.sel:
            return 1
        if 'input[name="t1"]' in self.sel:
            return 1
        return 0

    def select_option(self, value):
        self.page.events.append(("select_list", value))

    def all_inner_texts(self):
        return []


class FakePage:
    def __init__(self):
        self.events: list = []
        self.handlers: dict = {}
        self.reloaded = False
        self.url = "https://example.invalid/building?id=16&tt=99"
        self.main_frame = self
        self.keyboard = self
        self.screenshots: list[str] = []

    # keyboard
    def press(self, key):
        self.events.append(("press", key))

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, ms):
        pass

    def on(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def remove_listener(self, event, handler):
        self.handlers.get(event, []).remove(handler)

    def screenshot(self, path, full_page=False):
        self.events.append(("screenshot", self.reloaded))
        self.screenshots.append(path)
        with open(path, "wb") as fh:
            fh.write(b"png")

    def evaluate(self, js, arg=None):
        if "dialog_count" in js:
            self.events.append(("capture_form", self.reloaded))
            if self.reloaded:
                return {"dialog_count": 0, "fields": {}}
            return {
                "dialog_count": 1,
                "dialog_visible": True,
                "current_village": "08",
                "fields": {
                    "x": {"value": "134"},
                    "y": {"value": "-83"},
                    "listId": {"value": "2279", "text": "auto-dead-probe"},
                    "t1": {"value": "5"},
                },
            }
        if "toast" in js:
            self.events.append(("capture_msgs", self.reloaded))
            if self.reloaded:
                return []
            return [{"cls": "error", "visible": True, "text": "This village is too far away"}]
        return None


class _Req:
    resource_type = "xhr"
    method = "POST"
    url = "https://example.invalid/api/v1/farm-list/slot?token=abc123"
    post_data = "x=134&y=-83&checksum=zzz"


class _Resp:
    request = _Req()
    status = 200
    url = _Req.url

    def text(self):
        return '{"error":"too far","token":"secret"}'


class AddTargetDiagOrderingTest(unittest.TestCase):
    def _run(self, active=True, found_after_reload=False):
        page = FakePage()

        def click(box):
            page.events.append(("click", box.sel))
            if "save" in box.sel:
                for h in page.handlers.get("request", []):
                    h(_Req())
                for h in page.handlers.get("response", []):
                    h(_Resp())
            return True

        def open_lists(p, fresh=False):
            p.events.append(("reload", fresh))
            p.reloaded = True

        def list_farm_lists(p):
            if found_after_reload:
                return [{"id": 2279, "slots": []}]
            return [{"id": 2279}]

        def fill_missing_rows(p, fls, swords):
            if found_after_reload:
                return [{"list_id": 2279, "x": 134, "y": -83, "slot_id": 5, "active": True}]
            return []

        buf = io.StringIO()
        with contextlib.ExitStack() as st:
            st.enter_context(patch("travian.modules.farm_list._ensure_farm_list_expanded", lambda *a, **k: None))
            st.enter_context(patch("travian.modules.farm_list._farm_list_wrapper", lambda p, lid: p))
            st.enter_context(patch("travian.modules.farm_list.open_farm_lists", open_lists))
            st.enter_context(patch("travian.modules.farm_list.list_farm_lists", list_farm_lists))
            st.enter_context(patch("travian.modules.farm_list.fill_missing_rows", fill_missing_rows))
            st.enter_context(patch("travian.modules.farm_list.deactivate_slot", lambda *a, **k: True))
            st.enter_context(patch("travian.modules.patrol._click_locator", click))
            st.enter_context(patch("travian.modules.patrol._set_input", lambda *a, **k: None))
            st.enter_context(patch("travian.modules.patrol.red_sword_slots", lambda p: []))
            st.enter_context(patch("travian.modules.farm_list_ui.find_slot_id_in_dom", lambda *a, **k: None))
            st.enter_context(patch("travian.modules.farm_list_ui.wait_dialogs_closed", lambda *a, **k: False))
            st.enter_context(patch("travian.modules.farm_list_ui.dismiss_open_dialogs", lambda *a, **k: None))
            st.enter_context(contextlib.redirect_stdout(buf))
            # UI diagnostic behavior below the troop validation gateway.
            import inspect
            from travian.modules.farm_manager import role
            with role("manager"):
                ok = inspect.unwrap(dead_farm._add_slot_to_managed_list_ui)(
                    page, 2279, "auto-dead-probe", x=134, y=-83, unit="t1", troops=5, active=active
                )
        return page, ok, buf.getvalue()

    def _diag_line(self, out):
        lines = [l for l in out.splitlines() if l.startswith("dead_farm: add_diag ")]
        self.assertEqual(len(lines), 1, out)
        return json.loads(lines[0][len("dead_farm: add_diag "):])

    def test_failure_captures_before_reload(self):
        page, ok, out = self._run(active=True)
        self.assertFalse(ok)
        kinds = [e[0] for e in page.events]
        reload_idx = kinds.index("reload")
        shot_idx = kinds.index("screenshot")
        self.assertLess(shot_idx, reload_idx)
        self.assertFalse(page.events[shot_idx][1], "screenshot taken after reload")
        pre_msgs = [i for i, e in enumerate(page.events) if e[0] == "capture_msgs"]
        self.assertTrue(pre_msgs and pre_msgs[-1] < reload_idx)
        diag = self._diag_line(out)
        self.assertEqual(diag["outcome"], "not_present_after_save")
        texts = [m["text"] for m in diag["pre_reload"]["messages"]]
        self.assertIn("This village is too far away", texts)
        self.assertEqual(diag["before_save"]["fields"]["listId"]["value"], "2279")
        self.assertEqual(diag["responses"][0]["status"], 200)
        self.assertIn("too far", diag["responses"][0]["body"])
        self.assertNotIn("secret", diag["responses"][0]["body"])
        self.assertNotIn("abc123", diag["requests"][0]["url"])
        self.assertNotIn("zzz", diag["requests"][0]["post"])
        self.assertTrue(diag["screenshot"].endswith(".png"))
        self.assertIn("/data/add_diag/", diag["screenshot"])
        self.assertEqual(page.handlers.get("response", []), [], "listeners must be detached")
        # existing log line is unchanged
        self.assertIn("dead_farm: add not present after save auto-dead-probe 134|-83", out)

    def test_inactive_add_captures_before_its_earlier_reload(self):
        page, ok, out = self._run(active=False)
        self.assertFalse(ok)
        kinds = [e[0] for e in page.events]
        reload_idx = kinds.index("reload")
        shot_idx = kinds.index("screenshot")
        self.assertLess(shot_idx, reload_idx)
        diag = self._diag_line(out)
        texts = [m["text"] for m in diag["pre_reload"]["messages"]]
        self.assertIn("This village is too far away", texts)

    def test_success_after_reload_keeps_result_and_detaches(self):
        page, ok, out = self._run(active=True, found_after_reload=True)
        self.assertTrue(ok)
        self.assertNotIn("dead_farm: add_diag ", out)
        self.assertEqual(page.handlers.get("response", []), [])

    def test_redaction(self):
        self.assertNotIn("abc", redact("password=abc cookie: abc"))
        self.assertNotIn("1.2.3.4", redact("from 1.2.3.4"))
        self.assertNotIn("a@b.cc", redact("mail a@b.cc"))
        self.assertNotIn("qqq", redact_url("https://h/x?checksum=qqq&id=1"))
        self.assertIn("id=1", redact_url("https://h/x?checksum=qqq&id=1"))


if __name__ == "__main__":
    unittest.main()
