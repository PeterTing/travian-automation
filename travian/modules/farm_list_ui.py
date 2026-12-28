"""Unified fast Playwright UI write layer for Travian farm-list mutations.

Shared by both dead_farm.py (auto-dead-* managed lists) and
manual_farm_optimizer.py (non-oasis manual lists) so every row edit,
add, delete, and toggle uses the same DOM-first, short-poll browser interaction
without redundant full tt=99 page reloads.

Strictly standard Playwright browser UI interaction — never calls undocumented
internal endpoints.
"""
from __future__ import annotations

from typing import Any, Callable


_FIND_DIALOG_JS = r"""(unit) => {
    const visible = (el) => !!(el && (el.offsetParent !== null || el.getClientRects().length));
    const inputs = [...document.querySelectorAll('input.unitAmount[name="' + unit + '"], input[name="' + unit + '"]')]
        .filter((i) => visible(i) && i.closest('.dialogWrapper, .dialogV2, .dialog, [role=dialog]'));
    if (!inputs.length) return null;
    const inp = inputs[inputs.length - 1];
    return inp.closest('.dialogWrapper, .dialogV2, .dialog, [role=dialog]');
}"""

_SET_TROOPS_JS = r"""(dlg, targetMap) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    const units = [...dlg.querySelectorAll('input.unitAmount, input[name^="t"]')]
        .filter((i) => /^t\d+$/.test(i.name || ''));
    for (const u of Object.keys(targetMap)) {
        if (!units.some((i) => i.name === u)) return 'unit_input_missing:' + u;
    }
    for (const inp of units) {
        const want = Object.prototype.hasOwnProperty.call(targetMap, inp.name)
            ? String(Math.max(1, targetMap[inp.name]))
            : '0';
        setter.call(inp, want);
        inp.dispatchEvent(new Event('input', {bubbles: true}));
        inp.dispatchEvent(new Event('change', {bubbles: true}));
    }
    const got = {};
    for (const inp of units) got[inp.name] = inp.value;
    return got;
}"""

_SLOT_TROOPS_DOM_JS = r"""(slotId) => {
    const inp = document.querySelector('input[data-slot-id="' + slotId + '"]');
    if (!inp) return null;
    const row = inp.closest('tr.slot') || inp.closest('tr');
    if (!row) return null;
    const cell = row.querySelector('td.troops, td.troop, td[class*="troop"]') || row;
    const out = {};
    for (const icon of cell.querySelectorAll('i[class*="u"], img[class*="u"]')) {
        const cls = icon.className || '';
        const m = cls.match(/\bu(\d+)\b/) || cls.match(/unit[^\d]*(\d+)/i);
        if (!m) continue;
        const unitIdx = ((Number(m[1]) - 1) % 10) + 1;
        let txt = '';
        if (icon.nextElementSibling && /\d/.test(icon.nextElementSibling.textContent || '')) {
            txt = icon.nextElementSibling.textContent || '';
        } else if (icon.nextSibling && /\d/.test(icon.nextSibling.textContent || '')) {
            txt = icon.nextSibling.textContent || '';
        } else if (icon.parentElement) {
            txt = icon.parentElement.textContent || '';
        }
        const nm = txt.replace(/[,\s\u202c\u202d]+/g, '').match(/(\d+)/);
        const cnt = nm ? Number(nm[1]) : 0;
        if (cnt > 0) out['t' + unitIdx] = (out['t' + unitIdx] || 0) + cnt;
    }
    return Object.keys(out).length ? out : null;
}"""

_FIND_SLOT_ID_BY_COORD_JS = r"""(arg) => {
    const wrap = [...document.querySelectorAll('[data-list="' + arg.listId + '"]')]
        .map((m) => m.closest('.farmListWrapper') || m.parentElement)
        .find((w) => w && w.querySelectorAll('tr.slot').length > 0);
    if (!wrap) return null;
    const coordRe = new RegExp('\\(' + arg.x + '\\|' + arg.y + '\\)');
    const hrefRe = new RegExp('[?&]x=' + arg.x + '(?:&|$).*[?&]y=' + arg.y + '(?:&|$)');
    for (const tr of wrap.querySelectorAll('tr.slot')) {
        const box = tr.querySelector('input[data-slot-id]');
        if (!box) continue;
        const text = tr.textContent || '';
        const link = tr.querySelector('a[href]');
        const href = link ? (link.getAttribute('href') || '') : '';
        if (coordRe.test(text) || hrefRe.test(href)) {
            return box.getAttribute('data-slot-id');
        }
    }
    return null;
}"""


def ensure_farm_lists_open(page, *, fresh: bool = False) -> None:
    """Ensure the rally-point farm-list page is open without unnecessary 770KB reloads."""
    from travian.modules.farm_list import open_farm_lists

    open_farm_lists(page, fresh=fresh)


def dismiss_open_dialogs(page) -> None:
    """Close any open Travian modal dialog quickly without blind 300ms sleeps."""
    for _ in range(3):
        dlg = page.locator(".dialogWrapper, .dialogV2, .dialog")
        if dlg.count() == 0:
            return
        close_btn = dlg.first.locator(".dialogCancelButton, .closeButton, button.close, a.close")
        if close_btn.count() > 0:
            try:
                close_btn.first.click(force=True, timeout=800)
            except Exception:
                pass
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
        for _ in range(4):
            if page.locator(".dialogWrapper, .dialogV2, .dialog").count() == 0:
                return
            page.wait_for_timeout(50)


def wait_dialogs_closed(page, *, max_polls: int = 20, step_ms: int = 60) -> bool:
    """Poll until modal dialogs close after clicking Save/Delete."""
    for _ in range(max_polls):
        if page.locator(".dialogWrapper, .dialogV2, .dialog").count() == 0:
            return True
        page.wait_for_timeout(step_ms)
    return page.locator(".dialogWrapper, .dialogV2, .dialog").count() == 0


def scroll_slot_into_dom(page, list_id: int, slot_id: Any, max_steps: int = 40) -> bool:
    """Scroll a virtualized farm list until the target slot row is mounted in the DOM."""
    sel = 'tr.slot:has(input[data-slot-id="' + str(slot_id) + '"])'
    if page.locator(sel).count() > 0:
        return True
    rows = page.locator('.farmListWrapper:has([data-list="' + str(int(list_id)) + '"]) tr.slot')
    stagnant = 0
    for _ in range(max_steps):
        before = rows.count()
        if before == 0:
            return False
        scrolled = False
        try:
            scrolled = bool(page.evaluate(
                """(listId) => {
                    const wrap = [...document.querySelectorAll('[data-list="' + listId + '"]')]
                        .map((m) => m.closest('.farmListWrapper'))
                        .find((w) => w && w.querySelectorAll('tr.slot').length > 0);
                    if (!wrap) return false;
                    const trs = wrap.querySelectorAll('tr.slot');
                    if (!trs.length) return false;
                    trs[trs.length - 1].scrollIntoView({block: 'end', inline: 'nearest'});
                    return true;
                }""",
                int(list_id),
            ))
        except Exception:
            scrolled = False
        if not scrolled:
            try:
                rows.last.scroll_into_view_if_needed(timeout=1_500)
            except Exception:
                return page.locator(sel).count() > 0
        page.wait_for_timeout(100)
        if page.locator(sel).count() > 0:
            return True
        if rows.count() == before:
            stagnant += 1
            if stagnant >= 3:
                break
        else:
            stagnant = 0
    return page.locator(sel).count() > 0


def dom_click(locator, *, timeout_ms: int = 1_500) -> bool:
    """Dispatch pointer/mouse click events from the DOM with a short timeout (never 30s hang)."""
    js = """(el) => {
        el.scrollIntoView({block: 'center', inline: 'nearest'});
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
            const Ev = type.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent;
            try {
                el.dispatchEvent(new Ev(type, {bubbles: true, cancelable: true, view: window}));
            } catch (e) {
                el.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true}));
            }
        }
        try { if (typeof el.click === 'function') el.click(); } catch (e) {}
    }"""
    try:
        try:
            locator.evaluate(js, timeout=timeout_ms)
        except TypeError:
            # Test fakes may define evaluate(js) without timeout kwarg
            locator.evaluate(js)
        return True
    except Exception:
        return False


def slot_menu_dom_click(page, slot_id: Any) -> bool:
    """Open a slot's context menu by looking up the live DOM row by data-slot-id."""
    try:
        return bool(page.evaluate(
            """(slotId) => {
                const inp = document.querySelector('input[data-slot-id="' + slotId + '"]');
                const row = inp ? (inp.closest('tr.slot') || inp.closest('tr')) : null;
                if (!row) return false;
                const a = row.querySelector('td.openContextMenu a')
                    || row.querySelector('td.openContextMenu button')
                    || row.querySelector('td.openContextMenu');
                if (!a) return false;
                a.scrollIntoView({block: 'center', inline: 'nearest'});
                for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                    const Ev = type.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent;
                    try {
                        a.dispatchEvent(new Ev(type, {bubbles: true, cancelable: true, view: window}));
                    } catch (e) {
                        a.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true}));
                    }
                }
                return true;
            }""",
            str(slot_id),
        ))
    except Exception:
        return False


def context_menu_entry_dom_click(
    page,
    entry_selector: str = ".contextMenuWrapper button.entry.edit",
) -> bool:
    """Click the visible context-menu entry from the live DOM (stale-locator safe)."""
    try:
        return bool(page.evaluate(
            """(sel) => {
                const btns = [...document.querySelectorAll(sel)]
                    .filter((b) => b.offsetParent !== null || b.getClientRects().length);
                const b = btns[btns.length - 1];
                if (!b) return false;
                b.click();
                return true;
            }""",
            entry_selector,
        ))
    except Exception:
        return False


def edit_entry_dom_click(page) -> bool:
    """Click the visible context-menu Edit entry from the live DOM."""
    try:
        return bool(page.evaluate(
            """() => {
                const btns = [...document.querySelectorAll('.contextMenuWrapper button.entry.edit')]
                    .filter((b) => b.offsetParent !== null || b.getClientRects().length);
                const b = btns[btns.length - 1];
                if (!b) return false;
                b.click();
                return true;
            }"""
        ))
    except Exception:
        return False


def find_slot_id_in_dom(page, list_id: int, x: int, y: int) -> str | None:
    """Find a slot's data-slot-id by (x, y) in the expanded farm-list DOM without reloading."""
    try:
        res = page.evaluate(_FIND_SLOT_ID_BY_COORD_JS, {"listId": int(list_id), "x": int(x), "y": int(y)})
    except Exception:
        return None
    return str(res) if res is not None and str(res).strip() else None


def read_slot_troops_from_dom(
    page,
    list_id: int,
    slot_id: Any,
    *,
    scroll_fn: Callable | None = None,
) -> dict[str, int] | None:
    """Read a slot's troop counts from the live expanded DOM row (~10ms)."""
    from travian.modules.farm_list import _ensure_farm_list_expanded

    _scroll = scroll_fn or scroll_slot_into_dom
    try:
        _ensure_farm_list_expanded(page, int(list_id))
        row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
        if row.count() == 0:
            _scroll(page, int(list_id), slot_id)
        res = page.evaluate(_SLOT_TROOPS_DOM_JS, str(slot_id))
    except Exception:
        return None
    if not isinstance(res, dict):
        return None
    return {str(k): int(v or 0) for k, v in res.items()}


def open_slot_context_menu_and_click(
    page,
    list_id: int,
    slot_id: Any,
    entry_selector: str,
    *,
    allow_reload: bool = False,
    max_attempts: int = 2,
    scroll_fn: Callable | None = None,
    dismiss_dialogs_fn: Callable | None = None,
    dom_click_fn: Callable | None = None,
    menu_dom_click_fn: Callable | None = None,
    entry_dom_click_fn: Callable | None = None,
) -> tuple[bool, str]:
    """Open a slot's context menu and click entry_selector using DOM-first fast polling.

    Returns (True, "") on success or (False, fail_reason).
    """
    from travian.modules.farm_list import _dismiss_context_menu, _ensure_farm_list_expanded, open_farm_lists

    _scroll = scroll_fn or scroll_slot_into_dom
    _dismiss_dlgs = dismiss_dialogs_fn or dismiss_open_dialogs
    _dclick = dom_click_fn or dom_click
    _mclick = menu_dom_click_fn or slot_menu_dom_click

    def _click_entry() -> bool:
        if entry_dom_click_fn is not None:
            return bool(entry_dom_click_fn(page))
        if entry_selector == ".contextMenuWrapper button.entry.edit":
            return edit_entry_dom_click(page)
        return context_menu_entry_dom_click(page, entry_selector)

    _dismiss_dlgs(page)
    _dismiss_context_menu(page)
    if not _ensure_farm_list_expanded(page, int(list_id)):
        return False, "not_expanded"
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        _scroll(page, int(list_id), slot_id)
    if row.count() == 0:
        return False, "row_missing"
    menu = row.first.locator("td.openContextMenu a")
    if menu.count() == 0:
        return False, "no_menu"

    total_attempts = max(1, int(max_attempts)) + (1 if allow_reload else 0)
    reloaded = False
    last_fail = "no_edit_btn"

    for attempt in range(total_attempts):
        if allow_reload and attempt == total_attempts - 1:
            if reloaded:
                break
            reloaded = True
            try:
                open_farm_lists(page, fresh=True)
            except Exception:
                break
            _dismiss_dlgs(page)
            _dismiss_context_menu(page)
            if not _ensure_farm_list_expanded(page, int(list_id)):
                return False, "not_expanded"
            row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
            if row.count() == 0:
                _scroll(page, int(list_id), slot_id)
            if row.count() == 0:
                return False, "row_missing"
            menu = row.first.locator("td.openContextMenu a")
            if menu.count() == 0:
                return False, "no_menu"
        elif attempt > 0:
            _dismiss_context_menu(page)
            page.wait_for_timeout(120)
            if row.count() == 0:
                _scroll(page, int(list_id), slot_id)
            if row.count() == 0:
                return False, "row_missing"
            menu = row.first.locator("td.openContextMenu a")
            if menu.count() == 0:
                return False, "no_menu"

        # DOM-first menu click (~5ms, avoids 5s Playwright stability timeouts on virtualized rows).
        clicked = _mclick(page, slot_id)
        if not clicked:
            _scroll(page, int(list_id), slot_id)
            clicked = _mclick(page, slot_id)
        if not clicked and attempt == 0:
            try:
                menu.first.scroll_into_view_if_needed(timeout=1_000)
            except Exception:
                pass
            try:
                menu.first.click(timeout=1_500, force=True)
                clicked = True
            except Exception as exc:
                last_fail = f"menu_click:{type(exc).__name__}"
        if not clicked:
            clicked = _dclick(menu.first)
            if not clicked:
                last_fail = "menu_click:dom_failed"
                continue

        # Poll immediately, then every 60ms (up to ~1.2s) for the menu entry.
        entry_loc = page.locator(entry_selector)
        for poll_i in range(20):
            if _click_entry():
                return True, ""
            if entry_loc.count() > 0:
                break
            if poll_i < 19:
                page.wait_for_timeout(60)

        if entry_loc.count() == 0:
            last_fail = "no_edit_btn"
            continue

        if _click_entry():
            return True, ""
        try:
            entry_loc.first.click(timeout=1_500, force=True)
            return True, ""
        except Exception as exc:
            last_fail = f"edit_click:{type(exc).__name__}"
            if _click_entry() or _dclick(entry_loc.first):
                return True, ""

    _dismiss_context_menu(page)
    return False, last_fail


def edit_slot_troops_ui(
    page,
    list_id: int,
    slot_id: Any,
    *,
    target_map: dict[str, int],
    allow_reload: bool = True,
    verify_dom: bool = False,
    verify_view_fn: Callable[[Any, Any], dict[str, int] | None] | None = None,
    verify_dom_fn: Callable[[Any, int, Any], dict[str, int] | None] | None = None,
    on_missing_dialog: Callable[[], bool] | None = None,
    scroll_fn: Callable | None = None,
    dismiss_dialogs_fn: Callable | None = None,
    dom_click_fn: Callable | None = None,
    menu_dom_click_fn: Callable | None = None,
    entry_dom_click_fn: Callable | None = None,
) -> tuple[bool, str]:
    """Unified fast in-place troop editor for both managed and manual farm-list slots.

    Returns (ok, fail_reason).
    """
    from travian.modules.farm_list import open_farm_lists

    _dismiss_dlgs = dismiss_dialogs_fn or dismiss_open_dialogs
    _read_dom = verify_dom_fn or (lambda p, lid, sid: read_slot_troops_from_dom(p, lid, sid, scroll_fn=scroll_fn))

    norm_target = {str(u): max(1, int(cnt)) for u, cnt in target_map.items() if int(cnt or 0) > 0}
    if not norm_target:
        return False, "empty_target_map"
    primary_unit = next(iter(norm_target))

    ok_click, fail_why = open_slot_context_menu_and_click(
        page,
        int(list_id),
        slot_id,
        ".contextMenuWrapper button.entry.edit",
        allow_reload=allow_reload,
        max_attempts=2,
        scroll_fn=scroll_fn,
        dismiss_dialogs_fn=_dismiss_dlgs,
        dom_click_fn=dom_click_fn,
        menu_dom_click_fn=menu_dom_click_fn,
        entry_dom_click_fn=entry_dom_click_fn,
    )
    if not ok_click:
        _dismiss_dlgs(page)
        return False, fail_why

    try:
        dlg_handle = None
        for poll_i in range(35):
            dlg_handle = page.evaluate_handle(_FIND_DIALOG_JS, primary_unit).as_element()
            if dlg_handle is not None:
                break
            if poll_i < 34:
                page.wait_for_timeout(60)
        if dlg_handle is None:
            if on_missing_dialog is not None:
                _dismiss_dlgs(page)
                replaced = bool(on_missing_dialog())
                return (True, "") if replaced else (False, "replace_failed")
            _dismiss_dlgs(page)
            return False, "no_dialog_with_unit_input"

        set_res = dlg_handle.evaluate(_SET_TROOPS_JS, norm_target)
        if isinstance(set_res, str):
            _dismiss_dlgs(page)
            return False, set_res
        if not isinstance(set_res, dict) or any(str(set_res.get(u)) != str(cnt) for u, cnt in norm_target.items()):
            _dismiss_dlgs(page)
            return False, f"value_not_set:{set_res}"

        save = dlg_handle.query_selector('button.save, button[type="submit"].save, button[type="submit"]:not(.delete)')
        if save is None:
            _dismiss_dlgs(page)
            return False, "no_save_btn"
        try:
            save.evaluate("el => el.click()")
        except Exception:
            try:
                save.click(timeout=2_500, force=True)
            except Exception:
                return False, "save_click_failed"

        wait_dialogs_closed(page, max_polls=20, step_ms=60)
    finally:
        _dismiss_dlgs(page)

    if not verify_dom:
        return True, ""

    # Poll live React DOM first (~50-200ms) instead of reloading the full 770KB tt=99 page.
    got = None
    for poll_i in range(8):
        got = _read_dom(page, int(list_id), slot_id)
        positive = {k: v for k, v in got.items() if v > 0} if got is not None else None
        if positive == norm_target:
            return True, ""
        if poll_i < 7:
            page.wait_for_timeout(80)

    # Slow fallback only on DOM miss/mismatch.
    try:
        open_farm_lists(page, fresh=True)
    except Exception:
        pass
    got = verify_view_fn(page, slot_id) if verify_view_fn is not None else None
    if got is None:
        got = _read_dom(page, int(list_id), slot_id)
    if got is None:
        return False, "verify_unreadable"
    positive = {k: v for k, v in got.items() if v > 0}
    if positive != norm_target:
        return False, f"verify_mismatch:got={positive}:want={norm_target}"
    return True, ""
