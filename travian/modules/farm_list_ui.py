"""Unified fast Playwright UI write layer for Travian farm-list mutations.

Shared by both dead_farm.py (auto-dead-* managed lists) and
manual_farm_optimizer.py (non-oasis manual lists) so every row edit,
add, delete, and toggle uses the same DOM-first, short-poll browser interaction
without redundant full tt=99 page reloads.

Strictly standard Playwright browser UI interaction — never calls undocumented
internal endpoints.
"""
from __future__ import annotations

import time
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
    for (const icon of cell.querySelectorAll('i[class*="unit"], i[class*="u"], img[class*="u"]')) {
        const cls = icon.className || '';
        // Travian T4.6 renders: <i class="unit_small tribe3 t4"></i><span class="value">12</span>
        // Match explicit t1..t10 token FIRST so "tribe3" is NEVER mistaken for unit index 3!
        let unitKey = null;
        const mt = cls.match(/\b(t(?:10|[1-9]))\b/);
        if (mt) {
            unitKey = mt[1];
        } else {
            const mu = cls.match(/\bu(\d+)\b/);
            if (!mu) continue;
            unitKey = 't' + (((Number(mu[1]) - 1) % 10) + 1);
        }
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
        if (cnt > 0) out[unitKey] = (out[unitKey] || 0) + cnt;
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






_FAST_EDIT_SLOT_JS = r"""async (arg) => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const visible = (el) => !!(el && (el.offsetParent !== null || el.getClientRects().length));
    const clickEl = (el) => {
        if (!el) return;
        el.scrollIntoView({block: 'center', inline: 'nearest'});
        for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
            const Ev = type.startsWith('pointer') && window.PointerEvent ? PointerEvent : MouseEvent;
            try {
                el.dispatchEvent(new Ev(type, {bubbles: true, cancelable: true, view: window}));
            } catch (e) {
                el.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true}));
            }
        }
    };
    const t0 = performance.now();
    const listId = String(arg.listId);
    const slotId = String(arg.slotId);
    const targetMap = arg.targetMap || {};
    const primaryUnit = String(arg.primaryUnit || '');
    const verifyDom = Boolean(arg.verifyDom);

    // 1. Dismiss any lingering dialog or context menu in-page (~5ms)
    for (const btn of document.querySelectorAll('.dialogWrapper .dialogCancelButton, .dialogWrapper .closeButton, .dialogV2 .closeButton')) {
        if (visible(btn)) btn.click();
    }
    if (document.querySelector('.contextMenuWrapper')) {
        document.body.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, clientX: 5, clientY: 5}));
        document.body.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, clientX: 5, clientY: 5}));
        document.body.dispatchEvent(new MouseEvent('click', {bubbles: true, clientX: 5, clientY: 5}));
        await sleep(30);
    }
    const tDismiss = performance.now();

    // 2. Ensure farm list is expanded
    const marker = document.querySelector('[data-list="' + listId + '"]');
    const wrap = marker ? marker.closest('.farmListWrapper') : null;
    if (!wrap) return {ok: false, reason: 'no_wrapper', fallback: true};
    if (!wrap.classList.contains('expanded')) {
        const tog = wrap.querySelector('a.expandCollapse');
        if (!tog) return {ok: false, reason: 'no_toggle', fallback: true};
        tog.click();
        for (let i = 0; i < 60; i++) {
            if (wrap.classList.contains('expanded') && wrap.querySelector('tr.slot')) break;
            await sleep(50);
        }
        if (!wrap.classList.contains('expanded')) return {ok: false, reason: 'not_expanded', fallback: true};
    }
    const tExpand = performance.now();

    // 3. Locate slot row (scroll virtualized list in-page if needed)
    let inp = document.querySelector('input[data-slot-id="' + slotId + '"]');
    if (!inp) {
        let stagnant = 0;
        for (let step = 0; step < 35; step++) {
            const trs = wrap.querySelectorAll('tr.slot');
            const before = trs.length;
            if (!before) break;
            trs[before - 1].scrollIntoView({block: 'end', inline: 'nearest'});
            await sleep(60);
            inp = document.querySelector('input[data-slot-id="' + slotId + '"]');
            if (inp) break;
            if (wrap.querySelectorAll('tr.slot').length === before) {
                stagnant += 1;
                if (stagnant >= 3) break;
            } else {
                stagnant = 0;
            }
        }
    }
    if (!inp) return {ok: false, reason: 'row_missing', fallback: true};
    const row = inp.closest('tr.slot') || inp.closest('tr');
    if (!row) return {ok: false, reason: 'row_missing', fallback: true};
    const tScroll = performance.now();

    // 4. Click row context menu and poll in-page for Edit button
    const menuBtn = row.querySelector('td.openContextMenu a')
        || row.querySelector('td.openContextMenu button')
        || row.querySelector('td.openContextMenu');
    if (!menuBtn) return {ok: false, reason: 'no_menu', fallback: true};
    let editBtn = null;
    for (let attempt = 0; attempt < 2 && !editBtn; attempt++) {
        clickEl(menuBtn);
        for (let p = 0; p < 25; p++) {
            const btns = [...document.querySelectorAll('.contextMenuWrapper button.entry.edit')].filter(visible);
            if (btns.length) {
                editBtn = btns[btns.length - 1];
                break;
            }
            await sleep(40);
        }
    }
    if (!editBtn) return {ok: false, reason: 'no_edit_btn', fallback: true};
    editBtn.click();
    const tMenu = performance.now();

    // 5. Poll in-page for Edit dialog with primaryUnit input (up to ~8.1s for slow server)
    let dlg = null;
    for (let p = 0; p < 180; p++) {
        const inputs = [...document.querySelectorAll('input.unitAmount[name="' + primaryUnit + '"], input[name="' + primaryUnit + '"]')]
            .filter((i) => visible(i) && i.closest('.dialogWrapper, .dialogV2, .dialog, [role=dialog]'));
        if (inputs.length) {
            dlg = inputs[inputs.length - 1].closest('.dialogWrapper, .dialogV2, .dialog, [role=dialog]');
            break;
        }
        await sleep(40);
    }
    if (!dlg) return {ok: false, reason: 'no_dialog_with_unit_input', fallback: true};
    const tDialog = performance.now();

    // 6. Set all troop inputs via native value setter + input/change events
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    const units = [...dlg.querySelectorAll('input.unitAmount, input[name^="t"]')].filter((i) => /^t\d+$/.test(i.name || ''));
    for (const u of Object.keys(targetMap)) {
        if (!units.some((i) => i.name === u)) return {ok: false, reason: 'unit_input_missing:' + u, fallback: false};
    }
    for (const uinp of units) {
        const want = Object.prototype.hasOwnProperty.call(targetMap, uinp.name)
            ? String(Math.max(1, targetMap[uinp.name]))
            : '0';
        setter.call(uinp, want);
        uinp.dispatchEvent(new Event('input', {bubbles: true}));
        uinp.dispatchEvent(new Event('change', {bubbles: true}));
    }
    const tSet = performance.now();

    // 7. Click Save and poll in-page until dialog closes
    const saveBtn = dlg.querySelector('button.save, button[type="submit"].save, button[type="submit"]:not(.delete)');
    if (!saveBtn) return {ok: false, reason: 'no_save_btn', fallback: true};
    saveBtn.click();
    const tSave = performance.now();
    for (let p = 0; p < 180; p++) {
        const openDlgs = [...document.querySelectorAll('.dialogWrapper, .dialogV2, .dialog')].filter(visible);
        if (!openDlgs.length) break;
        await sleep(50);
    }
    const tClose = performance.now();

    // 8. Optional in-page DOM verify (matches Travian T4.6 <i class="unit_small tribe3 t4">)
    if (verifyDom) {
        let matched = false;
        for (let p = 0; p < 80; p++) {
            const curInp = document.querySelector('input[data-slot-id="' + slotId + '"]');
            const curRow = curInp ? (curInp.closest('tr.slot') || curInp.closest('tr')) : null;
            if (curRow) {
                const cell = curRow.querySelector('td.troops, td.troop, td[class*="troop"]') || curRow;
                const out = {};
                for (const icon of cell.querySelectorAll('i[class*="unit"], i[class*="u"], img[class*="u"]')) {
                    const cls = icon.className || '';
                    let uk = null;
                    const mt = cls.match(/\b(t(?:10|[1-9]))\b/);
                    if (mt) uk = mt[1];
                    else {
                        const mu = cls.match(/\bu(\d+)\b/);
                        if (!mu) continue;
                        uk = 't' + (((Number(mu[1]) - 1) % 10) + 1);
                    }
                    let txt = '';
                    if (icon.nextElementSibling && /\d/.test(icon.nextElementSibling.textContent || '')) txt = icon.nextElementSibling.textContent || '';
                    else if (icon.nextSibling && /\d/.test(icon.nextSibling.textContent || '')) txt = icon.nextSibling.textContent || '';
                    else if (icon.parentElement) txt = icon.parentElement.textContent || '';
                    const nm = txt.replace(/[,\s\u202c\u202d]+/g, '').match(/(\d+)/);
                    const cnt = nm ? Number(nm[1]) : 0;
                    if (cnt > 0) out[uk] = (out[uk] || 0) + cnt;
                }
                const keysA = Object.keys(out).sort();
                const keysB = Object.keys(targetMap).sort();
                if (keysA.length === keysB.length && keysA.every((k, idx) => k === keysB[idx] && out[k] === targetMap[k])) {
                    matched = true;
                    break;
                }
            }
            await sleep(60);
        }
        if (!matched) {
            return {ok: false, reason: 'verify_dom_timeout', fallback: true};
        }
    }
    const tEnd = performance.now();
    return {
        ok: true,
        reason: '',
        timings: {
            dismiss_ms: tDismiss - t0,
            expand_ms: tExpand - tDismiss,
            scroll_ms: tScroll - tExpand,
            menu_ms: tMenu - tScroll,
            dialog_ms: tDialog - tMenu,
            set_ms: tSet - tDialog,
            save_ms: tSave - tSet,
            close_ms: tClose - tSave,
            verify_ms: tEnd - tClose,
            total_ms: tEnd - t0,
        },
    };
}"""


_UI_TIMING: dict[str, float] = {}


def reset_ui_timing() -> None:
    """Reset per-step UI timing counters for a new batch (manual_opt or dead_farm sync)."""
    _UI_TIMING.clear()


def format_ui_timing() -> str:
    """Return a compact one-line ms timing breakdown for live profiling."""
    n = int(_UI_TIMING.get("edits", 0))
    if n <= 0:
        return "edits=0"
    total = float(_UI_TIMING.get("total_ms", 0.0))
    parts = [f"edits={n}", f"avg_ms={total / n:.0f}"]
    for k in ("dismiss_ms", "expand_ms", "scroll_ms", "menu_ms", "dialog_ms", "set_ms", "save_ms", "close_ms", "verify_ms"):
        v = float(_UI_TIMING.get(k, 0.0))
        if v >= 1.0:
            parts.append(f"{k[:-3]}={v / n:.0f}ms")
    rel = int(_UI_TIMING.get("reloads", 0))
    if rel:
        parts.append(f"reloads={rel}")
    return " ".join(parts)


def _rec_t(key: str, dt_ms: float) -> None:
    _UI_TIMING[key] = float(_UI_TIMING.get(key, 0.0)) + float(dt_ms)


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

    _t0 = time.monotonic()
    _dismiss_dlgs(page)
    _dismiss_context_menu(page)
    _t1 = time.monotonic()
    _rec_t("dismiss_ms", (_t1 - _t0) * 1000.0)
    if not _ensure_farm_list_expanded(page, int(list_id)):
        return False, "not_expanded"
    _t2 = time.monotonic()
    _rec_t("expand_ms", (_t2 - _t1) * 1000.0)
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        _scroll(page, int(list_id), slot_id)
    _t3 = time.monotonic()
    _rec_t("scroll_ms", (_t3 - _t2) * 1000.0)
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
                _rec_t("reloads", 1.0)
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


def edit_slot_troops_ui(page, list_id: int, slot_id: Any, *, target_map: dict[str, int], **kwargs) -> tuple[bool, str]:
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("edit"):
        return False, "writer_not_manager"
    from travian.modules.troop_gateway import execute

    def write(final):
        return _edit_slot_troops_ui_raw(page, list_id, slot_id, target_map={u: n for u, n in final.items()}, **kwargs)

    return execute(
        page, int(list_id), operation="edit", target=target_map, write=write,
        failure=lambda why: (False, why),
        succeeded=lambda result: bool(isinstance(result, tuple) and result[0]),
        slot_id=slot_id,
    )


def _edit_slot_troops_ui_raw(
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

    _et0 = time.monotonic()
    _rec_t("edits", 1.0)
    # Fast single-IPC in-page DOM UI path (~0.8-1.5s vs ~18.5s for 35 Playwright IPC calls).
    # Strictly standard DOM UI clicks; falls back cleanly to multi-step Playwright on any miss
    # or when custom test hooks (verify_dom_fn / on_missing_dialog) are provided.
    if hasattr(page, "evaluate"):
        try:
            _fast = page.evaluate(
                _FAST_EDIT_SLOT_JS,
                {
                    "listId": int(list_id),
                    "slotId": str(slot_id),
                    "targetMap": norm_target,
                    "primaryUnit": primary_unit,
                    "verifyDom": bool(verify_dom),
                },
            )
        except Exception:
            _fast = None
        if (
            isinstance(_fast, dict)
            and _fast.get("ok") is True
            and isinstance(_fast.get("timings"), dict)
        ):
            _ft = _fast.get("timings") or {}
            for _tk, _tv in _ft.items():
                if _tk != "total_ms":
                    _rec_t(_tk, float(_tv or 0.0))
            _rec_t("total_ms", (time.monotonic() - _et0) * 1000.0)
            return True, ""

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

    _et_menu = time.monotonic()
    _rec_t("menu_ms", (_et_menu - _et0) * 1000.0)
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

        _et_dlg = time.monotonic()
        _rec_t("dialog_ms", (_et_dlg - _et_menu) * 1000.0)
        set_res = dlg_handle.evaluate(_SET_TROOPS_JS, norm_target)
        _et_set = time.monotonic()
        _rec_t("set_ms", (_et_set - _et_dlg) * 1000.0)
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

        _et_save = time.monotonic()
        _rec_t("save_ms", (_et_save - _et_set) * 1000.0)
        wait_dialogs_closed(page, max_polls=20, step_ms=60)
    finally:
        _dismiss_dlgs(page)
    _et_close = time.monotonic()
    _rec_t("close_ms", (_et_close - _et_save) * 1000.0)

    if not verify_dom:
        _rec_t("total_ms", (_et_close - _et0) * 1000.0)
        return True, ""

    # Poll live React DOM first (up to 2.5s to cover Tailscale/API latency) instead of
    # reloading the full 770KB tt=99 page (~10s).
    got = None
    for poll_i in range(25):
        got = _read_dom(page, int(list_id), slot_id)
        positive = {k: v for k, v in got.items() if v > 0} if got is not None else None
        if positive == norm_target:
            _et_ver = time.monotonic()
            _rec_t("verify_ms", (_et_ver - _et_close) * 1000.0)
            _rec_t("total_ms", (_et_ver - _et0) * 1000.0)
            return True, ""
        if poll_i < 24:
            page.wait_for_timeout(100)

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


# ------------------------------------------------------------------ oasis-first drag-and-drop & Start All UI


def is_oasis_ordered_first(
    lists: dict[str, dict],
    rows_by_list: dict[str, list[dict]],
    *,
    classify_fn: Callable[[dict, list[dict]], str] | None = None,
    disabled_lids: set[str] | frozenset[str] | None = None,
) -> tuple[bool, list[dict]]:
    """Check whether every village places all active oasis lists above all active non-oasis lists.

    Travian T4.6 `button.startAllFarmLists` dispatches lists strictly in `(village, sortIndex)`
    top-to-bottom visual order. Keeping oasis lists at the top of each village ensures oasis
    raids always claim troops before dead-farm/manual lists.

    Returns `(all_ordered, moves_needed)` where each move dict is:
      `{"village_id": int, "oasis_list_id": str, "target_list_id": str, "oasis_sort": int, "target_sort": int}`
    """
    from travian.modules.farm_rules import is_holding_list_name, is_oasis_list as _canonical_oasis

    def _kind(fl: dict, rows: list[dict]) -> str:
        if classify_fn is not None:
            return classify_fn(fl, rows)
        if _canonical_oasis(fl, rows):
            return "oasis"
        return "other"

    disabled_set = {str(x) for x in (disabled_lids or ())}
    by_village: dict[int, list[dict]] = {}
    for lid, fl in (lists or {}).items():
        if str(lid) in disabled_set or is_holding_list_name(fl.get("name")):
            continue
        rows = rows_by_list.get(str(lid)) or []
        kind = _kind(fl, rows)
        active_cnt = sum(1 for r in rows if r.get("active"))
        # Include oasis lists even when temporarily 0-active (as long as they have rows)
        # so closer oasis lists like 08 oasis-1 (#483) are placed first before reopening.
        if kind != "oasis" and active_cnt <= 0:
            continue
        if kind == "oasis" and not rows:
            continue
        vid = fl.get("village_id")
        if vid is None:
            continue
        si = fl.get("sort_index")
        if si is None:
            # Missing sort_index -> cannot verify order safely.
            return False, [{"village_id": int(vid), "oasis_list_id": str(lid), "target_list_id": "", "reason": "missing_sort_index"}]
        dists = [float(r["distance"]) for r in rows if r.get("distance") is not None]
        min_dist = min(dists) if dists else float("inf")
        by_village.setdefault(int(vid), []).append({
            "id": str(lid),
            "sort_index": int(si),
            "kind": kind,
            "name": str(fl.get("name") or lid),
            "min_dist": min_dist,
        })

    moves: list[dict] = []
    for vid, items in by_village.items():
        items.sort(key=lambda x: x["sort_index"])
        oases = [x for x in items if x["kind"] == "oasis"]
        others = [x for x in items if x["kind"] != "oasis"]
        if not oases:
            continue
        # Desired oasis order: closest-first by minimum row distance when distances are known;
        # when any oasis list lacks distance data (e.g. DOM fallback), preserve current oasis
        # relative sort_index order so we never flip oasis-vs-oasis by arbitrary list id.
        all_dists_known = all(o["min_dist"] != float("inf") for o in oases)
        if all_dists_known:
            desired_oases = sorted(
                oases, key=lambda x: (x["min_dist"], int(x["id"]) if x["id"].isdigit() else 0)
            )
        else:
            desired_oases = sorted(oases, key=lambda x: x["sort_index"])
        desired_prefix_ids = [o["id"] for o in desired_oases]
        current_prefix_ids = [x["id"] for x in items[:len(desired_oases)]]
        if current_prefix_ids == desired_prefix_ids:
            continue
        # Find the last desired oasis index that is not already in the right position
        # relative to subsequent oasis lists and all non-oasis lists.
        cur_pos = {x["id"]: idx for idx, x in enumerate(items)}
        min_other_pos = min((cur_pos[x["id"]] for x in others), default=len(items))
        need_move_up_to = -1
        for idx, o in enumerate(desired_oases):
            p = cur_pos[o["id"]]
            if p > min_other_pos:
                need_move_up_to = idx
            elif any(p > cur_pos[later["id"]] for later in desired_oases[idx + 1:]):
                need_move_up_to = idx
        if need_move_up_to < 0:
            continue
        # Drag desired_oases[need_move_up_to] down to desired_oases[0] to the top in reverse order.
        # Never emit a self-drag (oasis_list_id == target_list_id).
        top_id = items[0]["id"]
        top_sort = items[0]["sort_index"]
        for o in reversed(desired_oases[:need_move_up_to + 1]):
            if o["id"] == top_id:
                continue
            moves.append({
                "village_id": vid,
                "oasis_list_id": o["id"],
                "target_list_id": top_id,
                "oasis_sort": o["sort_index"],
                "target_sort": top_sort,
                "name": o["name"],
            })
            top_id = o["id"]
            top_sort = o["sort_index"]
    return (len(moves) == 0), moves


def ensure_oasis_lists_first_ui(
    page,
    lists: dict[str, dict],
    rows_by_list: dict[str, list[dict]],
    *,
    classify_fn: Callable[[dict, list[dict]], str] | None = None,
    disabled_lids: set[str] | frozenset[str] | None = None,
    max_drags: int = 12,
) -> dict[str, Any]:
    """Drag misplaced active oasis lists above non-oasis lists using Travian's native drag handle.

    Strictly Playwright UI mouse drag-and-drop (`div.dragAndDrop[data-list=...]` -> top
    `.farmListHeader` inside the same village). Idempotent: performs 0 drags when already ordered.
    """
    ok, moves = is_oasis_ordered_first(
        lists, rows_by_list, classify_fn=classify_fn, disabled_lids=disabled_lids
    )
    if ok:
        return {"ok": True, "moved": 0, "errors": []}
    if any(m.get("reason") == "missing_sort_index" for m in moves):
        return {"ok": False, "moved": 0, "errors": ["missing_sort_index"]}

    dismiss_open_dialogs(page)
    # Collapse any expanded farm lists (where .slotsWrapper has non-zero height) so all
    # headers in a village fit on one viewport (~42px each) for reliable drag-and-drop.
    try:
        collapsed_cnt = page.evaluate(
            """() => {
                let n = 0;
                for (const wrap of document.querySelectorAll('.farmListWrapper, .dropContainer')) {
                    const slots = wrap.querySelector('.slotsWrapper');
                    const btn = wrap.querySelector('.farmListHeader a.expandCollapse');
                    if (slots && btn && slots.offsetHeight > 0) {
                        btn.click();
                        n += 1;
                    }
                }
                return n;
            }"""
        )
        if collapsed_cnt:
            page.wait_for_timeout(250)
    except Exception:
        pass

    moved = 0
    errors: list[str] = []
    for move in moves[:max(1, int(max_drags))]:
        oid = str(move["oasis_list_id"])
        tid = str(move["target_list_id"])
        if not oid or not tid or oid == tid:
            continue
        try:
            src = page.locator(f'div.dragAndDrop[data-list="{oid}"]').first
            dst = page.locator(f'div.dragAndDrop[data-list="{tid}"]').first
            if src.count() == 0 or dst.count() == 0:
                errors.append(f"handle_missing:{oid}->{tid}")
                continue
            dst.scroll_into_view_if_needed(timeout=2_000)
            src.scroll_into_view_if_needed(timeout=2_000)
            # Hover the drag handle so CSS :hover transitions opacity from 0 -> 1 before mousedown.
            try:
                src.hover(timeout=1_500, force=True)
                page.wait_for_timeout(120)
            except Exception:
                pass
            sbox = src.bounding_box(timeout=2_000)
            dbox_now = dst.bounding_box(timeout=2_000)
            if not sbox or not dbox_now:
                errors.append(f"no_bbox:{oid}->{tid}")
                continue
            # Aim near top-left edge of div.dragAndDrop so r.target is div.dragAndDrop itself
            # (not a nested icon/svg child) and matches a.classList.contains("dragAndDrop").
            sx = sbox["x"] + 3.0
            sy = sbox["y"] + 3.0
            dx = dbox_now["x"] + dbox_now["width"] / 2.0
            dy = max(10.0, dbox_now["y"] + dbox_now["height"] / 2.0)
            page.mouse.move(sx, sy)
            page.wait_for_timeout(60)
            page.mouse.down()
            page.wait_for_timeout(80)
            # Intermediate steps so React registers window mousemove + closestDropContainer.
            steps = 8
            for step in range(1, steps + 1):
                frac = step / steps
                page.mouse.move(sx + (dx - sx) * frac, sy + (dy - sy) * frac)
                page.wait_for_timeout(25)
            page.mouse.up()
            page.wait_for_timeout(500)
            moved += 1
        except Exception as exc:
            try:
                page.mouse.up()
            except Exception:
                pass
            errors.append(f"drag_error:{oid}:{type(exc).__name__}")
    return {"ok": len(errors) == 0 and moved > 0, "moved": moved, "errors": errors}



def plan_village_list_order(
    desired_by_vid: dict[int, list[str]],
    lists: list[dict],
) -> tuple[bool, list[dict]]:
    """Compute drag moves so each village's lists match desired_by_vid[vid] in sortIndex order.

    Returns (already_ordered, moves). Each move drags source_list_id onto target_list_id.
    """
    by_vid: dict[int, list[dict]] = {}
    for fl in lists or []:
        lid = fl.get("id")
        vid = fl.get("village_id")
        si = fl.get("sort_index")
        if lid is None or vid is None or si is None:
            continue
        by_vid.setdefault(int(vid), []).append({
            "id": str(lid),
            "sort_index": int(si),
            "name": str(fl.get("name") or lid),
        })

    moves: list[dict] = []
    for vid, desired_ids in (desired_by_vid or {}).items():
        items = sorted(by_vid.get(int(vid)) or [], key=lambda x: x["sort_index"])
        if len(items) < 2:
            continue
        present = {x["id"] for x in items}
        desired = [str(lid) for lid in desired_ids if str(lid) in present]
        for x in items:
            if x["id"] not in desired:
                desired.append(x["id"])
        cur_ids = [x["id"] for x in items]
        if cur_ids == desired:
            continue
        # Move out-of-order lists to the top in reverse desired order from the last misplaced index.
        last_bad = -1
        for idx, lid in enumerate(desired):
            if cur_ids[idx] != lid:
                last_bad = idx
        if last_bad < 0:
            continue
        top_id = cur_ids[0]
        for lid in reversed(desired[:last_bad + 1]):
            if lid == top_id:
                continue
            moves.append({
                "village_id": int(vid),
                "source_list_id": lid,
                "target_list_id": top_id,
            })
            top_id = lid
    return (len(moves) == 0), moves


def ensure_village_list_order_ui(
    page,
    desired_by_vid: dict[int, list[str]],
    lists: list[dict],
    *,
    max_drags: int = 12,
) -> dict[str, Any]:
    """Drag farm lists per village into desired_by_vid sortIndex order using native drag handles."""
    ok, moves = plan_village_list_order(desired_by_vid, lists)
    if ok:
        return {"ok": True, "moved": 0, "errors": []}

    dismiss_open_dialogs(page)
    try:
        collapsed_cnt = page.evaluate(
            """() => {
                let n = 0;
                for (const wrap of document.querySelectorAll('.farmListWrapper, .dropContainer')) {
                    const slots = wrap.querySelector('.slotsWrapper');
                    const btn = wrap.querySelector('.farmListHeader a.expandCollapse');
                    if (slots && btn && slots.offsetHeight > 0) {
                        btn.click();
                        n += 1;
                    }
                }
                return n;
            }"""
        )
        if collapsed_cnt:
            page.wait_for_timeout(250)
    except Exception:
        pass

    moved = 0
    errors: list[str] = []
    for mv in moves[:max(1, int(max_drags))]:
        oid = str(mv["source_list_id"])
        tid = str(mv["target_list_id"])
        if not oid or not tid or oid == tid:
            continue
        try:
            src = page.locator(f'div.dragAndDrop[data-list="{oid}"]').first
            dst = page.locator(f'div.dragAndDrop[data-list="{tid}"]').first
            if src.count() == 0 or dst.count() == 0:
                errors.append(f"handle_missing:{oid}->{tid}")
                continue
            dst.scroll_into_view_if_needed(timeout=2_000)
            src.scroll_into_view_if_needed(timeout=2_000)
            try:
                src.hover(timeout=1_500, force=True)
                page.wait_for_timeout(120)
            except Exception:
                pass
            sbox = src.bounding_box(timeout=2_000)
            dbox_now = dst.bounding_box(timeout=2_000)
            if not sbox or not dbox_now:
                errors.append(f"no_bbox:{oid}->{tid}")
                continue
            sx = sbox["x"] + 3.0
            sy = sbox["y"] + 3.0
            dx = dbox_now["x"] + dbox_now["width"] / 2.0
            dy = max(10.0, dbox_now["y"] + dbox_now["height"] / 2.0)
            page.mouse.move(sx, sy)
            page.wait_for_timeout(60)
            page.mouse.down()
            page.wait_for_timeout(80)
            for step in range(1, 9):
                frac = step / 8.0
                page.mouse.move(sx + (dx - sx) * frac, sy + (dy - sy) * frac)
                page.wait_for_timeout(25)
            page.mouse.up()
            page.wait_for_timeout(500)
            moved += 1
        except Exception as exc:
            try:
                page.mouse.up()
            except Exception:
                pass
            errors.append(f"drag_error:{oid}:{type(exc).__name__}")
    return {"ok": len(errors) == 0 and moved > 0, "moved": moved, "errors": errors}


def _parse_start_all_send_payload(body: dict) -> tuple[str | None, dict]:
    """Parse a single `POST /api/v1/farm-list/send` JSON response captured during Start All."""
    lists_arr = body.get("lists")
    if not isinstance(lists_arr, list) or not lists_arr:
        return None, {}
    item = lists_arr[0] if isinstance(lists_arr[0], dict) else {}
    lid = item.get("id")
    if lid is None:
        return None, {}
    lid_s = str(lid)
    targets = item.get("targets") or []
    arrivals: dict[str, Any] = {}
    raids_sent = 0
    errors: list[str] = []
    for t in targets:
        if not isinstance(t, dict):
            continue
        tid = t.get("id")
        err = t.get("error")
        if err:
            if tid is not None:
                arrivals[str(tid)] = None
            errors.append(str(err))
        else:
            raids_sent += 1
            if tid is not None:
                # Travian returns arrival timestamp (unix seconds) or remaining seconds if present.
                arrivals[str(tid)] = t.get("arrival") or t.get("arrivalTime") or True
    ok = raids_sent > 0 or (len(targets) > 0 and not errors)
    reason = "; ".join(dict.fromkeys(errors))[:200] if errors else ""
    return lid_s, {
        "ok": ok,
        "raids_sent": raids_sent,
        "arrivals": arrivals,
        "reason": reason,
        "targets_total": len(targets),
        "errors_count": len(errors),
        "error_samples": errors,
    }


def _record_start_all_payload(per_list: dict, body: dict) -> None:
    """Merge every list and every chunk returned by one Start all press."""
    lists_arr = body.get("lists")
    if not isinstance(lists_arr, list):
        return
    for item in lists_arr:
        if not isinstance(item, dict):
            continue
        lid, parsed = _parse_start_all_send_payload({"lists": [item]})
        if not lid:
            continue
        prev = per_list.get(lid)
        if prev is None:
            per_list[lid] = parsed
            continue
        prev["arrivals"].update(parsed["arrivals"])
        prev["raids_sent"] += parsed["raids_sent"]
        prev["targets_total"] += parsed["targets_total"]
        prev["errors_count"] += parsed["errors_count"]
        prev["error_samples"] = list(prev.get("error_samples") or []) + list(parsed.get("error_samples") or [])
        prev["ok"] = bool(prev["ok"] or parsed["ok"])
        prev["reason"] = "; ".join(dict.fromkeys(x for x in [prev.get("reason"), parsed.get("reason")] if x))[:200]


def click_start_all_farm_lists_ui(
    page,
    *,
    timeout_ms: int = 90_000,
    idle_done_ms: int = 2_500,
) -> dict[str, Any]:
    """Click Travian T4.6's native `button.startAllFarmLists` and collect per-list send results.

    Attaches a strictly read-only `page.on("response", ...)` observer for `/api/v1/farm-list/send`
    responses triggered by the browser's own Start All loop. Never intercepts or modifies requests.
    """
    dismiss_open_dialogs(page)
    btn = page.locator("button.startAllFarmLists").first
    if btn.count() == 0:
        return {"ok": False, "reason": "no_start_all_button", "per_list": {}, "total_raids": 0}
    try:
        classes = (btn.get_attribute("class") or "").split()
        if "disabled" in classes or btn.is_disabled():
            return {"ok": False, "reason": "start_all_disabled", "per_list": {}, "total_raids": 0}
    except Exception:
        pass

    per_list: dict[str, dict] = {}
    last_rx_at = [time.monotonic()]
    started_at = time.monotonic()

    def _on_response(resp) -> None:
        try:
            url = str(getattr(resp, "url", "") or "")
            if "/api/v1/farm-list/send" not in url:
                return
            last_rx_at[0] = time.monotonic()
            if getattr(resp, "status", 0) != 200:
                return
            body = resp.json()
            if isinstance(body, dict):
                _record_start_all_payload(per_list, body)
        except Exception:
            pass

    attached = False
    if hasattr(page, "on"):
        try:
            page.on("response", _on_response)
            attached = True
        except Exception:
            attached = False

    try:
        try:
            btn.scroll_into_view_if_needed(timeout=2_000)
        except Exception:
            pass
        try:
            btn.click(timeout=8_000)
        except Exception:
            # Overlay, animation, or a briefly disabled button: click through the DOM.
            try:
                btn.click(timeout=4_000, force=True)
            except Exception:
                btn.evaluate("el => el.click()")
        deadline = time.monotonic() + max(5.0, float(timeout_ms) / 1000.0)
        saw_cancel = False
        retried = [False]
        while time.monotonic() < deadline:
            page.wait_for_timeout(250)
            cancel_cnt = 0
            try:
                cancel_cnt = page.locator("button.cancelStartAllFarmLists").count()
            except Exception:
                cancel_cnt = 0
            if cancel_cnt > 0:
                saw_cancel = True
                continue
            # Cancel button gone (or never showed because few lists finished immediately).
            idle_ms = (time.monotonic() - last_rx_at[0]) * 1000.0
            if saw_cancel and idle_ms >= 600:
                break
            if per_list and idle_ms >= float(idle_done_ms):
                break
            # Do not give up after 5s. After hold toggles the list UI can stay busy,
            # and the first /farm-list/send response may arrive later than that.
            # A missed click is retried once only while the start button is still idle.
            if not saw_cancel and not per_list and (time.monotonic() - started_at) >= 8.0 and not retried[0]:
                retried[0] = True
                try:
                    still = page.locator("button.startAllFarmLists").count()
                    cancel_now = page.locator("button.cancelStartAllFarmLists").count()
                except Exception:
                    still, cancel_now = 0, 0
                if still > 0 and cancel_now == 0:
                    try:
                        btn.click(timeout=4_000, force=True)
                    except Exception:
                        try:
                            btn.evaluate("el => el.click()")
                        except Exception:
                            pass
                continue
            if not saw_cancel and not per_list and (time.monotonic() - started_at) >= 25.0:
                break
        # Dismiss any error summary modal that Start All may pop up when some lists had no troops.
        dismiss_open_dialogs(page)
    except Exception as exc:
        return {
            "ok": False,
            "reason": f"click_error:{type(exc).__name__}",
            "per_list": per_list,
            "total_raids": sum(int(v.get("raids_sent") or 0) for v in per_list.values()),
            "elapsed_s": round(time.monotonic() - started_at, 2),
        }
    finally:
        if attached and hasattr(page, "remove_listener"):
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

    total_raids = sum(int(v.get("raids_sent") or 0) for v in per_list.values())
    return {
        "ok": len(per_list) > 0,
        "reason": "" if per_list else "no_send_responses",
        "per_list": per_list,
        "total_raids": total_raids,
        "lists_sent": len(per_list),
        "elapsed_s": round(time.monotonic() - started_at, 2),
    }


def move_slot_via_edit(page, from_list_id: int, slot_id, to_list_id: int) -> tuple[bool, str]:
    """Move one farm-list row with the game's Edit dialog list dropdown.

    Row menu -> Edit -> select[name=listId] = target list -> Save. The game allows this
    while troops of the row are in transit, and the row keeps its troops and state.
    """
    from travian.modules.farm_list import open_farm_lists, _ensure_farm_list_expanded

    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("move"):
        return False, "writer_not_manager"
    if int(from_list_id) == int(to_list_id):
        return True, "same_list"
    # Read source (x, y), active state, and whether destination is a holding list before moving.
    from travian.modules.farm_rules import is_holding_list_name
    from travian.modules import farm_list as _flmod
    import json as _json
    src_xy = None
    src_was_active = False
    to_is_holding = False
    try:
        html0 = page.content()
        i0 = html0.find('{"bootstrapData"')
        if i0 >= 0:
            d0, _ = _json.JSONDecoder().raw_decode(html0[i0:])
            for _fl in ((d0.get("ownPlayer") or {}).get("farmLists") or []):
                if str(_fl.get("id")) == str(int(to_list_id)):
                    to_is_holding = is_holding_list_name(_fl.get("name"))
                if str(_fl.get("id")) == str(int(from_list_id)):
                    for _sl in _fl.get("slots") or []:
                        if str(_sl.get("id")) == str(slot_id):
                            _t = _sl.get("target") or {}
                            if _t.get("x") is not None and _t.get("y") is not None:
                                src_xy = (int(_t["x"]), int(_t["y"]))
                            src_was_active = bool(_sl.get("isActive"))
    except Exception:
        pass
    if to_is_holding and src_was_active and slot_id is not None:
        try:
            _deact = getattr(_flmod.deactivate_slot, "__wrapped__", _flmod.deactivate_slot)
            _deact(page, int(from_list_id), slot_id)
        except Exception:
            pass
    dismiss_open_dialogs(page)
    if not _ensure_farm_list_expanded(page, int(from_list_id)):
        return False, "list_not_expanded"
    scroll_slot_into_dom(page, int(from_list_id), slot_id)
    ok, why = open_slot_context_menu_and_click(
        page, int(from_list_id), slot_id, ".contextMenuWrapper button.entry.edit",
    )
    if not ok:
        dismiss_open_dialogs(page)
        return False, f"edit_menu:{why}"
    sel = page.locator('#farmListTargetForm select[name="listId"], .dialog select[name="listId"]')
    try:
        sel.first.wait_for(state="attached", timeout=8_000)
    except Exception:
        dismiss_open_dialogs(page)
        return False, "no_list_dropdown"
    try:
        sel.first.select_option(value=str(int(to_list_id)))
    except Exception as exc:
        dismiss_open_dialogs(page)
        return False, f"select_failed:{type(exc).__name__}"
    chosen = sel.first.evaluate("el => el.value")
    if str(chosen) != str(int(to_list_id)):
        dismiss_open_dialogs(page)
        return False, f"select_mismatch:{chosen}"
    save = page.locator('.dialog button.save, .dialogWrapper button.save, .dialog button[type="submit"].save')
    if save.count() == 0:
        dismiss_open_dialogs(page)
        return False, "no_save_btn"
    try:
        save.first.evaluate("el => el.click()")
    except Exception:
        try:
            save.first.click(timeout=3_000, force=True)
        except Exception:
            dismiss_open_dialogs(page)
            return False, "save_click_failed"
    wait_dialogs_closed(page, max_polls=40, step_ms=100)
    dismiss_open_dialogs(page)
    # Verify against fresh page data: the row must be in the destination list.
    try:
        open_farm_lists(page, fresh=True)
    except Exception:
        pass
    where = None
    moved_slot_id = None
    moved_is_active = False
    try:
        html = page.content()
        i = html.find('{"bootstrapData"')
        if i >= 0:
            data, _ = _json.JSONDecoder().raw_decode(html[i:])
            for fl in ((data.get("ownPlayer") or {}).get("farmLists") or []):
                for sl in fl.get("slots") or []:
                    _id_match = str(sl.get("id")) == str(slot_id)
                    _t = sl.get("target") or {}
                    _xy_match = (
                        src_xy is not None
                        and str(fl.get("id")) == str(int(to_list_id))
                        and _t.get("x") is not None
                        and _t.get("y") is not None
                        and (int(_t["x"]), int(_t["y"])) == src_xy
                    )
                    if _id_match or _xy_match:
                        where = fl.get("id")
                        moved_slot_id = sl.get("id")
                        moved_is_active = bool(sl.get("isActive"))
                        if int(where) == int(to_list_id):
                            break
                if where is not None and int(where) == int(to_list_id):
                    break
    except Exception:
        where = None
    if where is not None and int(where) == int(to_list_id):
        # Atomic read-back guarantee: a holding list must NEVER end up with an active row.
        if to_is_holding and moved_is_active and moved_slot_id is not None:
            try:
                _deact = getattr(_flmod.deactivate_slot, "__wrapped__", _flmod.deactivate_slot)
                if not _deact(page, int(to_list_id), moved_slot_id):
                    return False, "holding_still_active_after_move"
            except Exception:
                return False, "holding_deactivate_error"
        return True, ""
    if where is None:
        return False, "row_not_found_after_move"
    return False, f"still_in_list:{where}"
