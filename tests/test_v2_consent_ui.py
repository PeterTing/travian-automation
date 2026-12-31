"""Browser tests for v2 consent handling, onlyLosses and farm-list writes (local mock game)."""
from __future__ import annotations

import json
import os
import shutil
import unittest
from unittest.mock import patch

from travian.v2.action_log import ActionLogger
from travian.v2 import ui
from travian.v2.game_port import GamePort, ShadowModeWriteError


def browser_executable():
    for name in ("google-chrome", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return None


HTML = r"""<!doctype html><html><body>
<div id="rallyPointFarmList"><button class="createFarmList" onclick="edit(null)">Create</button><div id="lists"></div></div>
<div id="dialogs"></div>
<div id="cmpwrapper" class="cmpwrapper"></div>
<script type="application/json" id="state">STATE</script>
<script>
const initial = INITIAL;
let state = JSON.parse(document.getElementById('state').textContent);

async function persist() {
  await fetch('/save', {method:'POST', body:JSON.stringify(state)});
}
function closeDialog(){ document.getElementById('dialogs').innerHTML=''; }
function render(){
 document.getElementById('lists').innerHTML=state.lists.map(f =>
   '<div class="farmListWrapper expanded"><div data-list="'+f.id+'"><button class="editFarmListName" onclick="edit('+f.id+')">Edit</button></div></div>'
 ).join('');
}
function edit(id){
 const f=state.lists.find(x=>x.id===id) || {name:'',onlyLosses:false};
 document.getElementById('dialogs').innerHTML =
 '<div class="dialog farmListDialog"><div class="dialogCancelButton" onclick="closeDialog()">X</div>'+
 '<form onsubmit="save(event,'+JSON.stringify(id)+')">'+
 '<input name="listName" value="'+f.name+'">'+
 '<select name="villageId"><option value="18268">02</option></select>'+
 '<div class="onlyLossesSelection"><label class="checkbox">'+
 '<input type="checkbox" name="onlyLosses" style="opacity:0;position:absolute;pointer-events:none" '+(f.onlyLosses?'checked':'')+'>'+
 '<svg class="checkbox" width="18" height="18"></svg><div class="label">Only losses</div></label></div>'+
 '<button type="submit" class="save">Save</button>'+
 (id===null?'':'<button type="button" class="delete" onclick="removeList('+id+')">Delete</button>')+
 '</form></div>';
}
async function save(e,id){
 e.preventDefault();
 const form=e.target;
 const name=form.elements.listName.value;
 const losses=initial.ignoreSave ? false : form.elements.onlyLosses.checked;
 if(id===null) state.lists.push({id:state.next++,name,onlyLosses:losses,ownerVillage:{id:18268},slots:[],slotsAmount:0});
 else state.lists.find(f=>f.id===id).onlyLosses=losses;
 await persist(); closeDialog(); render();
}
function removeList(id){
 document.getElementById('dialogs').innerHTML =
 '<div class="dialog"><button class="cancel" onclick="closeDialog()">取消</button>'+
 '<button class="confirm" onclick="confirmRemove('+id+')">確定</button></div>';
}
async function confirmRemove(id){
 state.lists=state.lists.filter(f=>f.id!==id);
 await persist(); closeDialog(); render();
}
function consent(){
 const host=document.getElementById('cmpwrapper');
 const root=host.shadowRoot || host.attachShadow({mode:'open'});
 root.innerHTML='<div id="cmpbox" role="dialog" style="position:fixed;inset:0;background:rgba(0,0,0,.5);z-index:9999">'+
 '<span id="cmpwelcomebtnno"><a href="#" onclick="event.preventDefault();window.choice=\'no\';document.getElementById(\'cmpwrapper\').shadowRoot.innerHTML=\'\';">Reject all</a></span>'+
 '<span id="cmpwelcomebtnyes"><a href="#" onclick="event.preventDefault();window.choice=\'yes\';document.getElementById(\'cmpwrapper\').shadowRoot.innerHTML=\'\';">Accept all</a></span></div>';
}
render();
if(state.consent) { state.consent=false; persist().then(consent); }
</script></body></html>"""


class TestV2ConsentAndListWrites(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("playwright not installed")
        cls.pw = sync_playwright().start()
        try:
            kwargs = {"headless": True}
            exe = browser_executable()
            if exe:
                kwargs["executable_path"] = exe
                kwargs["args"] = ["--no-sandbox"]
            cls.browser = cls.pw.chromium.launch(**kwargs)
        except Exception as exc:
            cls.pw.stop()
            raise unittest.SkipTest(f"browser unavailable: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.state = {
            "next": 11,
            "consent": True,
            "lists": [
                {"id": 10, "name": "other", "onlyLosses": False,
                 "ownerVillage": {"id": 18268}, "slotsAmount": 0, "slots": []},
            ],
        }
        self.ignore_save = False
        self.page = self.browser.new_page()
        self.base = "https://rog.x1.asia.travian.com"

        def route(r):
            if r.request.url.endswith("/save"):
                self.state = json.loads(r.request.post_data)
                r.fulfill(status=200, body="ok")
                return
            data = {"bootstrapData": {}, "ownPlayer": {"farmLists": self.state["lists"]}}
            html = HTML.replace("STATE", json.dumps(self.state)).replace(
                "INITIAL", json.dumps({"ignoreSave": self.ignore_save})
            )
            html += '<script type="application/json">' + json.dumps(data) + "</script>"
            r.fulfill(status=200, content_type="text/html", body=html)

        self.page.route("**/*", route)
        self.page.goto(self.base + "/building?id=16&tt=99")
        self.page.locator("#cmpwrapper #cmpbox").wait_for(state="visible")
        self.env = patch.dict(os.environ, {"TRAVIAN_SERVER": self.base})
        self.env.start()
        self.open_patch = patch(
            "travian.modules.farm_list.open_farm_lists",
            side_effect=lambda page, fresh=False: page.goto(self.base + "/building?id=16&tt=99"),
        )
        self.open_patch.start()
        self.logger = ActionLogger()
        self.port = GamePort(page=self.page, shadow_mode=False, action_logger=self.logger, server=self.base)
        from travian.v2.game_port import V1Primitives
        self.port.primitives = V1Primitives(
            open_farm_lists=lambda page, fresh=False: page.goto(self.base + "/building?id=16&tt=99"),
            list_farm_lists=ui.read_live_farm_lists,
        )

    def tearDown(self):
        self.open_patch.stop()
        self.env.stop()
        self.page.close()

    def test_shadow_dom_consent_create_toggle_delete(self):
        lid = self.port.create_list(18268, "v2-test", only_losses=True)
        self.assertEqual(lid, 11)
        self.assertTrue(self.state["lists"][1]["onlyLosses"])
        self.assertEqual(self.page.locator("#cmpwrapper #cmpbox").count(), 0)

        self.assertTrue(self.port.set_only_losses("v2-test", False))
        self.assertFalse(self.state["lists"][1]["onlyLosses"])
        self.assertTrue(self.port.set_only_losses("v2-test", True))
        self.assertTrue(self.state["lists"][1]["onlyLosses"])

        self.assertTrue(self.port.delete_list("v2-test", expected_list_id=lid, expected_village_id=18268))
        self.assertEqual([f["id"] for f in self.state["lists"]], [10])
        consent = [r for r in self.logger.records if r.action == "dismiss_consent_dialog" and r.phase == "outcome"]
        self.assertTrue(consent)
        self.assertEqual(consent[0].readback["choice"], "reject_all")

    def test_late_consent_dialog_is_dismissed_during_action(self):
        self.port._guard_write("test")
        self.page.evaluate("() => consent()")
        self.page.locator("button.createFarmList").click(timeout=5_000)
        self.assertEqual(self.page.evaluate("() => window.choice"), "no")
        self.assertEqual(self.page.locator(".dialog:visible").count(), 1)

    def test_unsaved_only_losses_is_reported_as_failure(self):
        self.ignore_save = True
        self.page.reload()
        result = self.port.create_list(18268, "v2-test", only_losses=True)
        self.assertFalse(result)
        outcomes = [r for r in self.logger.records if r.action == "create_list" and r.phase == "outcome"]
        self.assertEqual(outcomes[-1].result, "mismatch")
        self.assertFalse(self.port.set_only_losses("v2-test", True))

    def test_delete_refuses_nonempty_or_wrong_list(self):
        self.state["lists"][0]["slots"] = [{"id": 1}]
        self.state["lists"][0]["slotsAmount"] = 1
        with self.assertRaisesRegex(RuntimeError, "farm_list_not_empty"):
            self.port.delete_list("other", expected_list_id=10)
        with self.assertRaisesRegex(RuntimeError, "farm_list_not_unique"):
            self.port.delete_list("other", expected_list_id=999)
        self.assertEqual(len(self.state["lists"]), 1)

    def test_shadow_and_wrong_server_do_not_touch_dialog(self):
        self.port.shadow_mode = True
        with self.assertRaises(ShadowModeWriteError):
            self.port.create_list(18268, "v2-test")
        self.port.shadow_mode = False
        self.port.server = "ts6.x1.international.travian.com"
        with self.assertRaisesRegex(RuntimeError, "server_mismatch"):
            self.port.create_list(18268, "v2-test")
        self.assertTrue(self.page.locator("#cmpwrapper #cmpbox").is_visible())

    def test_live_reader_returns_rows_and_troops(self):
        self.state["lists"][0]["slots"] = [{
            "id": 5, "target": {"x": -30, "y": 181, "name": "target", "type": 1},
            "troop": {"t4": 2, "t5": 0}, "isActive": False, "distance": 12,
        }]
        self.state["consent"] = False
        self.page.goto(self.base + "/building?id=16&tt=99")
        rows = self.port.fetch_live_farm_lists(refresh=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].troops, {"t4": 2})
        self.assertFalse(rows[0].active)


if __name__ == "__main__":
    unittest.main()
