"""v2 helpers for Travian's consent dialog, farm-list dialogs and fresh readbacks."""
from __future__ import annotations

import json
import re
from typing import Any

from travian.v2.rules import clean_troops

CONSENT_DIALOG = "#cmpwrapper #cmpbox"
CONFIRM_TEXT = re.compile(r"^\s*(確定|確認|刪除|移除|是|OK|Ok|Yes|Confirm|Delete|Remove)\s*$")


def read_raw_farm_lists(page: Any) -> list[dict[str, Any]]:
    """Parse the full farm lists, including slots, embedded in the current page."""
    html = page.content()
    i = html.find('{"bootstrapData"')
    if i < 0:
        raise RuntimeError("farm_list_readback_missing: no bootstrap data on page")
    data, _ = json.JSONDecoder().raw_decode(html[i:])
    lists = (data.get("ownPlayer") or {}).get("farmLists")
    if not isinstance(lists, list):
        raise RuntimeError("farm_list_readback_missing: no farmLists in page data")
    return lists


def read_live_farm_lists(page: Any) -> list[dict[str, Any]]:
    """v2 reader: v1 list_farm_lists returns only a slot count, so parse the rows here."""
    out = []
    for fl in read_raw_farm_lists(page):
        owner = fl.get("ownerVillage") or {}
        rows = []
        for s in fl.get("slots") or []:
            t = s.get("target") or {}
            last = s.get("lastRaid") or {}
            rows.append({
                "slot_id": s.get("id"),
                "x": t.get("x"),
                "y": t.get("y"),
                "target_name": t.get("name") or "",
                "target_type": t.get("type"),
                "distance": s.get("distance") if s.get("distance") is not None else 10.0,
                "troops": clean_troops(s.get("troop") or {}),
                "haul": sum(int(v or 0) for v in (last.get("raidedResources") or {}).values()),
                "booty_max": int(last.get("bootyMax") or 0),
                "icon": last.get("icon"),
                "active": bool(s.get("isActive")),
            })
        out.append({
            "id": fl.get("id"),
            "list_id": fl.get("id"),
            "name": fl.get("name"),
            "village_id": owner.get("id"),
            "only_losses": fl.get("onlyLosses"),
            "slots": rows,
        })
    return out


def close_game_dialogs(page: Any) -> None:
    """Close leftover game dialogs through their visible close button."""
    for _ in range(3):
        dialogs = page.locator(".dialog:visible")
        if dialogs.count() == 0:
            return
        close = dialogs.last.locator(".dialogCancelButton")
        if close.count() and close.first.is_visible():
            close.first.click(timeout=5_000)
        else:
            page.keyboard.press("Escape")
        page.wait_for_timeout(150)
    if page.locator(".dialog:visible").count():
        raise RuntimeError("game_dialog_did_not_close")


def set_only_losses_checkbox(dlg: Any, enabled: bool) -> None:
    """Toggle the transparent onlyLosses input through its visible label and verify it."""
    box = dlg.locator('input[name="onlyLosses"]').first
    box.wait_for(state="attached", timeout=8_000)
    want = bool(enabled)
    if bool(box.is_checked()) == want:
        return
    if box.is_disabled():
        raise RuntimeError("only_losses_checkbox_disabled")
    label = dlg.locator('label:has(input[name="onlyLosses"])').first
    if label.count() == 0:
        box_id = box.get_attribute("id")
        if box_id:
            label = dlg.locator(f'label[for="{box_id}"]').first
    if label.count() and label.is_visible():
        text = label.locator(".label").first
        target = text if text.count() and text.is_visible() else label
        target.click(timeout=8_000)
    else:
        # No label: use the checkbox itself, still as a normal (non-forced) click.
        box.click(timeout=8_000)
    for _ in range(10):
        if bool(box.is_checked()) == want:
            return
        dlg.page.wait_for_timeout(100)
    raise RuntimeError(f"only_losses_checkbox_not_changed:want={want},got={bool(box.is_checked())}")


def confirm_delete(page: Any, *, removed: Any, timeout_polls: int = 20) -> bool:
    """Click a deletion confirmation if one appears. Return True when a confirmation was clicked.

    Never click controls belonging to an Edit Farm List / Edit Target dialog.
    """
    for _ in range(timeout_polls):
        if removed():
            return False
        dialogs = page.locator(".dialog:visible, .dialogV2:visible")
        for i in range(dialogs.count() - 1, -1, -1):
            dlg = dialogs.nth(i)
            if dlg.locator('input[name="listName"], input[name="x"]').count():
                continue
            buttons = dlg.locator("button")
            matches = []
            for j in range(buttons.count()):
                b = buttons.nth(j)
                if not b.is_visible():
                    continue
                cls = (b.get_attribute("class") or "").split()
                txt = (b.inner_text() or "").strip()
                if "cancel" in cls or "close" in cls:
                    continue
                if CONFIRM_TEXT.match(txt) or any(c in cls for c in ("confirm", "ok", "delete")):
                    matches.append(b)
            if len(matches) == 1:
                matches[0].click(timeout=8_000)
                return True
            if len(matches) > 1:
                raise RuntimeError("delete_confirmation_ambiguous")
        page.wait_for_timeout(100)
    return False
