"""Farm list. Check Gold Club, list farm lists, and start them."""

import random
import re
import time

from travian.browser import WAIT_FOR_TIMEOUT_MS
from travian.config import SERVER
from travian.modules.patrol import (
    TRIBE_NAMES,
    TROOP_CHECK_SECONDS,
    UNITS,
    _home_troops,
    can_resume_row,
    clearing_budget,
    clear_choice,
    learn_village,
    list_has_active,
    normalize_patrol,
    outgoing_marks,
    patrol_action,
    read_player,
    red_sword_slots,
    remember_villages,
    send_clear,
    stamp_clear_arrival,
    stamp_farm_arrival,
    target_key,
    target_kind,
    troop_check_due,
    wave_need,
    _goto,
)
from travian.store import update

name = "farm_list"

DORF1 = f"{SERVER}/dorf1.php"
FARM_LIST = f"{SERVER}/build.php?id=39&gid=16&tt=99"

# Last-raid icon for a full win with no troop losses (green cross).
SAFE_LAST_RAID = "attack_won_withoutLosses_small"
# Each list is sent again on its own clock: at least 9 minutes, and the click
# starts by 10 minutes so the real gap still finishes inside 11 minutes.
MIN_GAP_SECONDS = 9 * 60
SEND_BY_SECONDS = 10 * 60
MAX_GAP_SECONDS = 11 * 60
# Interval encoded in the list title, e.g. "inf (15 mins)" or "spawn rainbow - (5 mins)".
MINS_IN_NAME = re.compile(r"(\d+)\s*mins?", re.IGNORECASE)


def minutes_from_name(list_name: str) -> int | None:
    match = MINS_IN_NAME.search(list_name or "")
    return int(match.group(1)) if match else None


def next_gap_seconds() -> int:
    """Schedule the next click between 9 and 10 minutes, leaving a minute under the 11-minute cap."""
    return random.randint(MIN_GAP_SECONDS, SEND_BY_SECONDS)


def farm_list_due(
    farm_list: dict,
    last_sent: dict,
    next_due: dict | None = None,
    now: float | None = None,
) -> bool:
    """Due on this list's own clock. At 10 minutes it is due even if the random stamp is later."""
    key = str(farm_list["id"])
    now = time.time() if now is None else now
    sent = last_sent.get(key)
    due_at = (next_due or {}).get(key)
    if sent is not None and (now - float(sent)) >= SEND_BY_SECONDS:
        return True
    if due_at is not None and now >= float(due_at):
        return True
    if (
        sent is not None
        and due_at is not None
        and (now - float(sent)) >= MAX_GAP_SECONDS
        and float(due_at) <= float(sent) + MAX_GAP_SECONDS
    ):
        return True
    if due_at is not None:
        return False
    if sent is None:
        return True
    return (now - float(sent)) >= MIN_GAP_SECONDS


def _pause(page, low: int = 1, high: int = 3) -> None:
    page.wait_for_timeout(random.randint(low, high) * 1000)


def _read_gold_club(page):
    return page.evaluate(
        """() => {
            const match = document.documentElement.innerHTML.match(/"goldClub":(true|false)/);
            return match ? match[1] : null;
        }"""
    )


def gold_club_activated(page) -> bool:
    """Return True when the account's Gold Club is active."""
    raw = _read_gold_club(page)
    if raw is None:
        page.goto(DORF1, wait_until="domcontentloaded")
        page.locator("#stockBar").wait_for()
        raw = _read_gold_club(page)
    if raw is None:
        raise RuntimeError("Gold Club status was not on the page")
    return raw == "true"


def _farm_list_href(page) -> str | None:
    href = page.evaluate(
        """() => {
            const links = [...document.querySelectorAll("a[href]")].map((node) => node.getAttribute("href") || "");
            return links.find((href) => href.includes("tt=99") && href.includes("gid=16"))
                || links.find((href) => href.includes("gid=16"))
                || null;
        }"""
    )
    if not href:
        return None
    if not href.startswith("http"):
        href = f"{SERVER}/{href.lstrip('/')}"
    if "tt=99" not in href:
        href = f"{href}{'&' if '?' in href else '?'}tt=99"
    return href


def _absolute_href(href: str) -> str:
    if href.startswith("http"):
        absolute = href
    else:
        absolute = f"{SERVER}/{href.lstrip('/')}"
    if "tt=99" not in absolute and "gid=16" in absolute:
        absolute = f"{absolute}{'&' if '?' in absolute else '?'}tt=99"
    return absolute


def _rally_slot_href(page) -> str | None:
    """The village map stores the rally point as gid 16. Its slot is not always 39."""
    info = page.evaluate(
        """() => {
            const html = document.documentElement.innerHTML;
            const marker = html.includes('"gid":16') ? '"gid":16' : "gid=16";
            const index = html.indexOf(marker);
            const snippet = index < 0 ? "" : html.slice(Math.max(0, index - 140), index + 80).replace(/\\s+/g, " ");
            const id = (snippet.match(/"(?:id|aid|buildingId)":(\\d+)/) || snippet.match(/id=(\\d+)/) || [])[1] || "";
            const node = document.querySelector('[data-gid="16"]');
            const href = node ? (node.getAttribute("href") || "") : "";
            return {id, href, snippet: snippet.slice(0, 180)};
        }"""
    )
    print(
        f"rally hint id={info.get('id') or '-'} href={info.get('href') or '-'} snippet={info.get('snippet') or '-'}",
        flush=True,
    )
    href = info.get("href") or ""
    if href:
        return _absolute_href(href)
    slot = info.get("id") or ""
    if slot:
        return f"{SERVER}/build.php?id={slot}&gid=16&tt=99"
    return None


def _farm_list_ready(page) -> bool:
    try:
        page.locator("#rallyPointFarmList").wait_for(timeout=8_000)
    except Exception:
        return False
    print(f"farm list opened via {page.url}", flush=True)
    return True


def _open_href(page, href: str) -> bool:
    page.goto(href, wait_until="domcontentloaded")
    found = _farm_list_href(page)
    if found and found != href:
        page.goto(found, wait_until="domcontentloaded")
    if _farm_list_ready(page):
        return True
    slot_href = _rally_slot_href(page)
    if slot_href and slot_href != href:
        page.goto(slot_href, wait_until="domcontentloaded")
        return _farm_list_ready(page)
    return False


def _open_rally_building(page) -> bool:
    """New village pages link the rally point as /building?id=16&inslot=39, not build.php?id=39."""
    page.goto(f"{SERVER}/village", wait_until="domcontentloaded")
    slot = page.locator('.buildingSlot[data-gid="16"] a[href*="inslot"]')
    try:
        slot.first.wait_for(timeout=15_000)
    except Exception:
        print("rally slot missing", flush=True)
        return False
    href = slot.first.get_attribute("href") or ""
    print(f"rally building {href}", flush=True)
    if not href:
        return False
    page.goto(_absolute_href(href), wait_until="domcontentloaded")
    try:
        page.locator("#rallyPointFarmList").wait_for(timeout=8_000)
        print(f"farm list opened via {page.url}", flush=True)
        return True
    except Exception:
        pass
    tabs = page.evaluate(
        """() => [...document.querySelectorAll('a[href*="inslot"], a[href*="tab="]')].slice(0, 12).map((node) => ({
            text: (node.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 40),
            href: node.getAttribute("href") || "",
        }))"""
    )
    print(f"building tabs {tabs}", flush=True)
    farm_tab = next(
        (
            item for item in tabs
            if any(word in f"{item.get('text', '')} {item.get('href', '')}".lower() for word in ("farm", "搶羊", "tt=99"))
        ),
        None,
    )
    if farm_tab and farm_tab.get("href"):
        page.goto(_absolute_href(farm_tab["href"]), wait_until="domcontentloaded")
        if _farm_list_ready(page):
            return True
    try:
        with open("/tmp/building.html", "w", encoding="utf-8") as handle:
            handle.write(page.content())
        print(f"building page without farm list {page.url}", flush=True)
    except Exception:
        pass
    return False


def _click_saved_farm_list_link(page) -> bool:
    """The village sidebar link is the live route. A full page load of that URL is sent back to the village."""
    link = page.locator('a[href*="tt=99"]')
    if link.count() == 0:
        return False
    try:
        link.first.click(timeout=8_000, force=True)
    except Exception:
        return False
    return _farm_list_ready(page)


def open_village_lists(page, village_id) -> None:
    """Farm-list rows for other villages are not drawn until that village is open."""
    url = f"{SERVER}/building?id=16&tt=99"
    if village_id:
        url += f"&newdid={int(village_id)}"
    _goto(page, url)
    page.locator("#rallyPointFarmList").wait_for(timeout=15_000)


def open_farm_lists(page) -> None:
    """Open the rally-point farm-list tab. The old build.php?id=39 link now returns to the village."""
    if page.locator("#rallyPointFarmList").count():
        return
    if not gold_club_activated(page):
        raise RuntimeError("Gold Club is not activated")
    _goto(page, f"{SERVER}/building?id=16&tt=99")
    try:
        page.locator("#rallyPointFarmList").wait_for(timeout=15_000)
    except Exception as error:
        try:
            page.screenshot(path="/tmp/farm-open-fail.png", full_page=False)
        except Exception:
            pass
        raise RuntimeError(f"farm list page missing at {page.url}") from error
    print(f"farm list opened via {page.url}", flush=True)


def _ensure_farm_lists(page) -> None:
    if page.locator("#rallyPointFarmList").count() == 0:
        open_farm_lists(page)


def _read_drawn_rows(page, list_id: int) -> list:
    return page.evaluate(
        """(listId) => {
            const marks = [...document.querySelectorAll('[data-list="' + listId + '"]')];
            let wrap = null;
            let best = -1;
            for (const mark of marks) {
                const candidate = mark.closest(".farmListWrapper") || mark.parentElement;
                if (!candidate) continue;
                const count = candidate.querySelectorAll("tr.slot").length;
                if (count > best) {
                    best = count;
                    wrap = candidate;
                }
            }
            if (!wrap) return {rows: [], slot_nodes: 0, marks: marks.length};
            const rows = [];
            for (const tr of wrap.querySelectorAll("tr.slot")) {
                const box = tr.querySelector('input[name="selectOne"]');
                const text = tr.textContent || "";
                const link = tr.querySelector("a[href]");
                const href = link ? (link.getAttribute("href") || "") : "";
                const fromText = text.match(/\\((-?\\d+)\\|(-?\\d+)\\)/);
                const fromHref = href.match(/[?&]x=(-?\\d+).*(?:[?&]y=)(-?\\d+)/);
                const coord = fromText || fromHref;
                const icon = tr.querySelector("i.lastRaidState");
                const cls = icon ? (icon.className || "") : "";
                const clock = text.match(/\\d{2}:\\d{2}:\\d{2}/);
                rows.push({
                    slot_id: box ? box.getAttribute("data-slot-id") : null,
                    x: coord ? Number(coord[1]) : null,
                    y: coord ? Number(coord[2]) : null,
                    off: tr.classList.contains("disabled"),
                    loss: cls.includes("attack_lost"),
                    won_loss: cls.includes("withLosses") && !cls.includes("withoutLosses"),
                    icon_class: cls,
                    raid_at: clock ? clock[0] : "",
                    oasis: /oasis|綠洲/i.test(text),
                    natar: /natar|納塔/i.test(text),
                    target_name: (link && link.textContent || "").trim(),
                });
            }
            return {rows, slot_nodes: wrap.querySelectorAll("tr.slot").length, marks: marks.length};
        }""",
        list_id,
    ) or {"rows": [], "slot_nodes": 0, "marks": 0}


def _rows_from_json(data, list_id: int) -> list:
    """Pull farm-list targets out of whatever JSON the expand request returned."""
    found = []

    def walk(node) -> None:
        if isinstance(node, dict):
            target = node.get("target") or node.get("coordinates") or {}
            raid = node.get("lastRaid") or node.get("last_raid") or {}
            x = target.get("x", node.get("x"))
            y = target.get("y", node.get("y"))
            if x is not None and y is not None and raid:
                icon = str(raid.get("icon") or raid.get("state") or "")
                found.append({
                    "slot_id": node.get("id") or node.get("slotId"),
                    "x": int(x),
                    "y": int(y),
                    "off": node.get("isActive") is False,
                    "loss": icon in {"3", "attack_lost", "attack_lost_small"} or "attack_lost" in icon,
                    "icon_class": icon,
                    "raid_at": str(raid.get("time") or raid.get("date") or ""),
                    "oasis": True,
                    "list_id": list_id,
                })
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return found


def _capture_expand_rows(page, list_id: int) -> list:
    payloads = []

    def handle(response) -> None:
        try:
            if "json" not in (response.headers.get("content-type") or ""):
                return
            payloads.append((response.url, response.json()))
        except Exception:
            return

    page.on("response", handle)
    _click_list_open(page, list_id)
    page.wait_for_timeout(1200)
    try:
        page.remove_listener("response", handle)
    except Exception:
        pass
    rows = []
    noted = 0
    for url, data in payloads:
        if "farm" not in url and "list" not in url and str(list_id) not in url:
            if noted < 2:
                print(f"patrol fetch other {list_id} {url[:140]}", flush=True)
                noted += 1
            continue
        extracted = _rows_from_json(data, list_id)
        print(f"patrol fetch {list_id} rows={len(extracted)} {url[:140]}", flush=True)
        rows.extend(extracted)
    return rows


def _click_list_open(page, list_id: int) -> None:
    toggle = page.locator(
        f'a.expandCollapse[data-list="{list_id}"], [data-list="{list_id}"]'
    )
    if toggle.count() == 0:
        return
    try:
        toggle.first.click(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return
    page.wait_for_timeout(700)


def _visible_list_rows(page, farm_list: dict) -> list:
    """Every row of one farm list. Long lists only draw the rows that have been scrolled into view."""
    list_id = int(farm_list["id"])
    opened = _ensure_farm_list_expanded(page, list_id)
    target = int(farm_list.get("slots") or 0)
    found = {}
    slot_nodes = 0
    stagnant = 0
    for attempt in range(40):
        drawn = _read_drawn_rows(page, list_id)
        slot_nodes = int(drawn.get("slot_nodes") or 0)
        for row in drawn.get("rows") or []:
            if row.get("x") is None or row.get("y") is None:
                continue
            found[(int(row["x"]), int(row["y"]))] = row
        if target and len(found) >= target:
            break
        if attempt == 0 and (not opened or slot_nodes == 0):
            for row in _capture_expand_rows(page, list_id):
                if row.get("x") is None or row.get("y") is None:
                    continue
                found[(int(row["x"]), int(row["y"]))] = row
            if target and len(found) >= target:
                break
            continue
        before = len(found)
        last = page.locator(f'.farmListWrapper:has([data-list="{list_id}"]) tr.slot').last
        if last.count() == 0:
            break
        try:
            last.scroll_into_view_if_needed(timeout=2_000)
        except Exception:
            break
        page.wait_for_timeout(200)
        if len(found) == before:
            stagnant += 1
            if stagnant >= 2:
                break
        else:
            stagnant = 0
    rows = []
    for row in found.values():
        row["list_id"] = list_id
        row["village_id"] = farm_list.get("village_id")
        rows.append(row)
    if target and len(rows) < target:
        print(
            f"patrol list {farm_list.get('name') or list_id} dom {len(rows)} of {target} nodes={slot_nodes}",
            flush=True,
        )
    return rows


def merge_visible_rows(slots: list, visible: list) -> list:
    """Overlay on-screen rows onto the page data. A visible loss becomes a red sword."""
    index = {}
    for slot in slots:
        if slot.get("x") is None or slot.get("y") is None:
            continue
        index[(str(slot.get("list_id")), int(slot["x"]), int(slot["y"]))] = slot
    for row in visible:
        key = (str(row["list_id"]), int(row["x"]), int(row["y"]))
        slot = index.get(key)
        state = "off" if row.get("off") else "on"
        if slot is None:
            slot = {
                "list_id": row["list_id"],
                "village_id": row.get("village_id"),
                "slot_id": row.get("slot_id"),
                "x": row["x"],
                "y": row["y"],
                "icon": "3" if row.get("loss") else ("2" if row.get("won_loss") else "1"),
                "raid_at": row.get("raid_at") or "",
                "active": state == "on",
                "active_state": state,
                "troops": {},
                "target_name": "oasis" if row.get("oasis") else "",
            }
            slots.append(slot)
            index[key] = slot
            continue
        if row.get("slot_id"):
            slot["slot_id"] = row["slot_id"]
        if row.get("loss"):
            slot["icon"] = "3"
        elif row.get("won_loss"):
            slot["icon"] = "2"
        elif "withoutLosses" in str(row.get("icon_class") or ""):
            slot["icon"] = "1"
        incoming = str(row.get("raid_at") or "")
        try:
            incoming_unix = float(incoming) > 1_000_000_000
        except ValueError:
            incoming_unix = False
        try:
            kept_unix = float(slot.get("raid_at") or 0) > 1_000_000_000
        except ValueError:
            kept_unix = False
        if incoming_unix or (incoming and not kept_unix):
            slot["raid_at"] = incoming
        slot["active_state"] = state
        slot["active"] = state == "on"
        if row.get("village_id") and not slot.get("village_id"):
            slot["village_id"] = row["village_id"]
        if row.get("oasis"):
            slot["is_oasis"] = True
        elif row.get("natar") or row.get("target_name"):
            slot["is_oasis"] = False
        if row.get("natar"):
            slot["target_name"] = f"{slot.get('target_name') or ''} Natars".strip()
        elif row.get("target_name") and not slot.get("target_name"):
            slot["target_name"] = row["target_name"]
    return slots


def list_farm_lists(page) -> list:
    _ensure_farm_lists(page)
    raw = page.evaluate(
        """() => {
            const script = [...document.scripts].map((node) => node.textContent || "").find((text) => text.includes('"farmLists"'));
            if (!script) return [];
            const marker = "viewData: ";
            const start = script.indexOf(marker);
            if (start < 0) return [];
            let depth = 0;
            let end = start + marker.length;
            for (let index = end; index < script.length; index += 1) {
                const char = script[index];
                if (char === "{") depth += 1;
                else if (char === "}") {
                    depth -= 1;
                    if (depth === 0) {
                        end = index + 1;
                        break;
                    }
                }
            }
            const data = JSON.parse(script.slice(start + marker.length, end));
            const villages = Object.fromEntries((data.ownPlayer.villages || []).map((village) => [village.id, village.name]));
            return (data.ownPlayer.farmLists || []).map((farmList) => ({
                id: farmList.id,
                name: farmList.name,
                slots: farmList.slotsAmount,
                running_raids: farmList.runningRaidsAmount,
                last_started: farmList.lastStartedTime,
                village_id: farmList.ownerVillage ? farmList.ownerVillage.id : null,
                village: farmList.ownerVillage ? villages[farmList.ownerVillage.id] || "" : "",
            }));
        }"""
    )
    return raw


def _is_disabled(button) -> bool:
    classes = (button.get_attribute("class") or "").split()
    return "disabled" in classes


def _slot_id(row) -> str | None:
    checkbox = row.locator('input[name="selectOne"]')
    if checkbox.count() == 0:
        return None
    return checkbox.first.get_attribute("data-slot-id")


def _last_raid_classes(row) -> list[str]:
    icon = row.locator("i.lastRaidState")
    if icon.count() == 0:
        return []
    return (icon.first.get_attribute("class") or "").split()


def _should_deactivate(row) -> bool:
    """Active targets with a last raid that is not without-loss. No last raid → keep."""
    classes = _last_raid_classes(row)
    if not classes:
        return False
    return SAFE_LAST_RAID not in classes


def _next_unsafe_active_row(scope):
    """Return the first active slot whose last raid is not a green without-loss cross."""
    rows = scope.locator("tr.slot:not(.disabled)")
    for index in range(rows.count()):
        row = rows.nth(index)
        if _should_deactivate(row):
            return row
    return None


def _dismiss_context_menu(page) -> None:
    wrapper = page.locator(".contextMenuWrapper")
    if wrapper.count() == 0:
        return
    page.keyboard.press("Escape")
    try:
        wrapper.first.wait_for(state="hidden", timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        page.locator("body").click(position={"x": 5, "y": 5}, force=True)


def _farm_list_wrapper(page, list_id: int):
    return page.locator(f'.farmListWrapper:has([data-list="{list_id}"])')


def _ensure_farm_list_expanded(page, list_id: int) -> bool:
    """Expand a farm list so slot rows (and last-raid icons) are in the DOM."""
    wrapper = _farm_list_wrapper(page, list_id)
    if wrapper.count() == 0:
        return False
    classes = (wrapper.first.get_attribute("class") or "").split()
    if "expanded" in classes:
        return True
    if "collapsed" not in classes:
        return False

    toggle = wrapper.locator("a.expandCollapse")
    if toggle.count() == 0:
        return False
    toggle.first.click(timeout=WAIT_FOR_TIMEOUT_MS)
    _pause(page, 1, 2)
    expanded = page.locator(f'.farmListWrapper.expanded:has([data-list="{list_id}"])')
    try:
        expanded.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return False

    table = expanded.locator("table.slots")
    if table.count() and "noSlots" not in ((table.first.get_attribute("class") or "").split()):
        try:
            expanded.locator("tr.slot").first.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
        except Exception:
            return False
    return True


def activate_slot(page, list_id: int, slot_id) -> bool:
    """Turn one switched-off farm-list row back on after its clearing troops have left."""
    if not _ensure_farm_list_expanded(page, int(list_id)):
        return False
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        return False
    if "disabled" not in ((row.first.get_attribute("class") or "").split()):
        return True
    _dismiss_context_menu(page)
    menu = row.first.locator("td.openContextMenu a")
    if menu.count() == 0:
        return False
    try:
        menu.first.click(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return False
    button = page.locator(".contextMenuWrapper button.entry.activate")
    if button.count() == 0:
        _dismiss_context_menu(page)
        return False
    try:
        button.first.click(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return False
    enabled = page.locator(f'tr.slot:not(.disabled):has(input[data-slot-id="{slot_id}"])')
    try:
        enabled.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return False
    return True


def _slot_is_off(page, slot_id) -> bool:
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        return False
    return "disabled" in ((row.first.get_attribute("class") or "").split())


def deactivate_slot(page, list_id: int, slot_id) -> str:
    """Turn off one farm-list row.

    Returns "closed" when this call switched it off, "already" when the row was
    already off, and "" when it could not be switched off.
    """
    if not _ensure_farm_list_expanded(page, int(list_id)):
        return ""
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        return ""
    result = _deactivate_row(page, row.first)
    if result is None:
        return ""
    return "already" if result.get("already") else "closed"


def _deactivate_row(page, row) -> dict | None:
    slot_id = _slot_id(row)
    if not slot_id:
        return None
    if "disabled" in ((row.get_attribute("class") or "").split()):
        return {"slot_id": slot_id, "already": True}

    _dismiss_context_menu(page)
    menu = row.locator("td.openContextMenu a")
    if menu.count() == 0:
        return None
    try:
        menu.first.scroll_into_view_if_needed(timeout=2_000)
        menu.first.click(timeout=WAIT_FOR_TIMEOUT_MS, force=True)
    except Exception:
        return None

    button = page.locator(".contextMenuWrapper button.entry.deactivate")
    if button.count() == 0:
        _dismiss_context_menu(page)
        return None
    try:
        button.first.click(timeout=WAIT_FOR_TIMEOUT_MS, force=True)
    except Exception:
        return None

    disabled = page.locator(f'tr.slot.disabled:has(input[data-slot-id="{slot_id}"])')
    try:
        disabled.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return None
    return {"slot_id": slot_id}


def deactivate_unsafe_active_targets(page, *, list_id: int | None = None) -> dict:
    """Before sending, turn off active targets whose last raid was not without loss."""
    _ensure_farm_lists(page)
    scope = page.locator("#rallyPointFarmList")
    if list_id is not None:
        scope = _farm_list_wrapper(page, list_id)
        if scope.count() == 0:
            return {"deactivated": 0, "targets": [], "reason": "farm list missing"}
        if not _ensure_farm_list_expanded(page, list_id):
            return {"deactivated": 0, "targets": [], "reason": "expand failed"}
        scope = _farm_list_wrapper(page, list_id)

    deactivated = []
    while True:
        row = _next_unsafe_active_row(scope)
        if row is None:
            break
        result = _deactivate_row(page, row)
        if result is None:
            return {
                "deactivated": len(deactivated),
                "targets": deactivated,
                "reason": "deactivate control missing",
            }
        deactivated.append(result)
        _pause(page, 1, 3)

    return {"deactivated": len(deactivated), "targets": deactivated}


def _raids_from_send(payload: dict) -> dict:
    raids_sent = 0
    errors = []
    arrivals = []
    for farm_list in payload.get("lists") or []:
        if farm_list.get("error"):
            errors.append(farm_list["error"])
        for target in farm_list.get("targets") or []:
            coord = target.get("coordinates") or target.get("target") or {}
            try:
                point_x = int(coord.get("x", target.get("x")))
                point_y = int(coord.get("y", target.get("y")))
            except (TypeError, ValueError):
                point_x = point_y = None
            slot_id = target.get("slotId") or target.get("id") or target.get("targetId")
            failed = bool(target.get("error"))
            if failed:
                errors.append(target["error"])
            else:
                raids_sent += 1
            arrival = None
            for field in ("arrivalTime", "arrival", "time", "endTime", "date"):
                try:
                    number = float(target.get(field) or 0)
                except (TypeError, ValueError):
                    continue
                if number > 1_000_000_000:
                    arrival = number
                    break
            arrivals.append({
                "x": point_x,
                "y": point_y,
                "at": arrival,
                "slot_id": None if slot_id is None else str(slot_id),
                "failed": failed,
            })
    result = {"started": raids_sent > 0, "raids_sent": raids_sent, "arrivals": arrivals}
    if errors and raids_sent == 0:
        result["reason"] = errors[0]
    return result


def _pause_unsent(patrol, farm_list, slots, send, page, expected: int | None = None) -> None:
    """Turn off active rows this send did not launch. They wait for a later clear."""
    sent = [item for item in (send.get("arrivals") or []) if not item.get("failed")]
    raids_sent = int(send.get("raids_sent") or 0)
    if not sent or raids_sent <= 0:
        return
    identified = [
        item
        for item in sent
        if item.get("slot_id") or (item.get("x") is not None and item.get("y") is not None)
    ]
    list_name = farm_list.get("name") or "?"
    if len(identified) < raids_sent:
        print(f"patrol pause skipped {list_name} response missing row ids", flush=True)
        return
    sent_slots = {str(item["slot_id"]) for item in identified if item.get("slot_id")}
    sent_points = {
        (int(item["x"]), int(item["y"]))
        for item in identified
        if item.get("x") is not None and item.get("y") is not None
    }
    if not sent_slots and not sent_points:
        return
    active = [slot for slot in slots if slot.get("active") and slot.get("slot_id") is not None]
    limit = expected if expected is not None else len(active)
    shortfall = int(limit) - raids_sent
    if shortfall <= 0:
        return
    missing = []
    for slot in active:
        try:
            point = (int(slot["x"]), int(slot["y"]))
        except (TypeError, ValueError):
            continue
        if str(slot["slot_id"]) in sent_slots or point in sent_points:
            continue
        missing.append((slot, point))
    if len(missing) > shortfall:
        print(
            f"patrol pause skipped {list_name} unmatched={len(missing)} shortfall={shortfall}",
            flush=True,
        )
        return
    paused = patrol.setdefault("paused", {})
    changed = False
    for slot, point in missing:
        turned_off = deactivate_slot(page, int(farm_list["id"]), slot["slot_id"])
        if not turned_off:
            print(f"patrol pause failed {list_name} {point[0]}|{point[1]}", flush=True)
            continue
        paused[target_key(farm_list["id"], point[0], point[1])] = {
            "list_id": farm_list["id"],
            "slot_id": str(slot["slot_id"]),
            "x": point[0],
            "y": point[1],
            "village_id": slot.get("village_id") or farm_list.get("village_id"),
            "at": time.time(),
        }
        changed = True
        print(f"patrol pause {list_name} {point[0]}|{point[1]} not sent this round", flush=True)
    if changed:
        _save_patrol(patrol)


def _stamp_followed(patrol, opened, red_slots, sent_at: float, arrivals) -> None:
    """Remember when the farm wave sent right after a clear should arrive."""
    by_xy = {}
    for item in arrivals or []:
        if item.get("failed") or item.get("x") is None or item.get("y") is None or not item.get("at"):
            continue
        by_xy[(int(item["x"]), int(item["y"]))] = item["at"]
    changed = False
    for item in opened or []:
        key = target_key(item["list_id"], item["x"], item["y"])
        record = (patrol.get("sent") or {}).get(key)
        if not record:
            continue
        if not item.get("fresh"):
            continue
        if record.get("followed"):
            print(
                f"patrol follow locked {item['x']}|{item['y']} "
                f"clear_arrive={record.get('clear_arrive')} farm_arrive={record.get('farm_arrive')}",
                flush=True,
            )
            continue
        slot = next(
            (
                candidate
                for candidate in red_slots
                if str(candidate.get("list_id")) == str(item["list_id"])
                and int(candidate.get("x")) == int(item["x"])
                and int(candidate.get("y")) == int(item["y"])
            ),
            {},
        )
        exact = by_xy.get((int(item["x"]), int(item["y"])))
        stamp_farm_arrival(
            record,
            sent_at,
            slot.get("distance") or record.get("distance"),
            record.get("tribe"),
            slot.get("troops") or record.get("troops") or {},
            exact,
        )
        record["followed"] = True
        changed = True
        print(
            f"patrol follow {item['x']}|{item['y']} "
            f"clear_arrive={record.get('clear_arrive')} farm_arrive={record.get('farm_arrive')}",
            flush=True,
        )
    if changed:
        _save_patrol(patrol)


def _save_click_view(page, name: str) -> None:
    try:
        page.screenshot(path=f"/tmp/farm-click-{name}.png", full_page=False)
    except Exception:
        return


def _start_count(button) -> int | None:
    try:
        text = button.inner_text(timeout=1_000) or ""
    except Exception:
        return None
    match = re.search(r"\((\d+)\)", text)
    return int(match.group(1)) if match else None


def _click_and_count_raids(page, button, *, response_timeout: int = 20_000) -> dict:
    """Click Start. The pointer path misses when the list sits outside the visible window, so the button sends itself."""
    _save_click_view(page, "before")
    try:
        button.scroll_into_view_if_needed(timeout=3_000)
    except Exception:
        pass
    click_timeout = 2_000 if response_timeout < 10_000 else 4_000
    try:
        with page.expect_response("**/api/v1/farm-list/send", timeout=response_timeout) as sent:
            try:
                button.click(timeout=click_timeout)
            except Exception:
                button.evaluate("node => node.click()")
        _save_click_view(page, "after")
        return _raids_from_send(sent.value.json())
    except Exception:
        _save_click_view(page, "timeout")
        raise


def start_farm_list(page, *, list_id: int | None = None, name: str | None = None, index: int = 0) -> dict:
    """Start one farm list by id, name, or position. The first list is the default."""
    lists = list_farm_lists(page)
    if list_id is not None:
        chosen = next((item for item in lists if item["id"] == list_id), None)
    elif name is not None:
        chosen = next((item for item in lists if item["name"] == name), None)
    elif 0 <= index < len(lists):
        chosen = lists[index]
    else:
        chosen = None
    if chosen is None:
        return {"started": False, "raids_sent": 0, "reason": "no farm list"}

    pruned = deactivate_unsafe_active_targets(page, list_id=chosen["id"])
    if pruned.get("reason"):
        return {
            "started": False,
            "raids_sent": 0,
            "reason": pruned["reason"],
            "deactivated": pruned.get("deactivated", 0),
            "farm_list": chosen,
        }

    wrapper = page.locator(f'.farmListWrapper:has([data-list="{chosen["id"]}"])')
    button = wrapper.locator(".farmListHeader button.startFarmList")
    if button.count() == 0:
        return {
            "started": False,
            "raids_sent": 0,
            "reason": "start button missing",
            "deactivated": pruned["deactivated"],
            "farm_list": chosen,
        }
    if _is_disabled(button):
        return {
            "started": False,
            "raids_sent": 0,
            "reason": "disabled",
            "deactivated": pruned["deactivated"],
            "farm_list": chosen,
        }

    _pause(page, 1, 2)
    result = _click_and_count_raids(page, button)
    result["farm_list"] = chosen
    result["deactivated"] = pruned["deactivated"]
    return result


def _save_patrol(patrol: dict) -> None:
    """Write each clear as soon as it leaves, so a crashed round cannot send it again."""

    def mutate(data):
        current = data["automations"]["farm_list"].get("patrol") or {}
        current["sent"] = dict(patrol.get("sent") or {})
        current["failed"] = dict(patrol.get("failed") or {})
        current["villages"] = patrol.get("villages") or current.get("villages") or {}
        if patrol.get("account_tribe") is not None:
            current["account_tribe"] = patrol.get("account_tribe")
        current["checked_at"] = float(patrol.get("checked_at") or 0)
        current["allowance"] = dict(patrol.get("allowance") or {})
        current["paused"] = dict(patrol.get("paused") or {})
        data["automations"]["farm_list"]["patrol"] = current

    update(mutate)


def _remember_gap(next_due: dict, key: str, sent_at: float) -> int:
    gap = next_gap_seconds()
    next_due[key] = sent_at + gap
    return gap


def _patrol_list(
    page,
    farm_list: dict,
    slots: list,
    patrol: dict,
    *,
    due_ids: set[str],
    committed: dict,
    budgets: dict,
    clear_due: bool,
    before_clear=None,
) -> dict:
    """Clear red swords only when this list still has a target switched on."""
    follow = False
    left_page = False
    sent_now = []
    stopped = []
    pending = False
    waiting = False
    to_open = []
    list_id = farm_list["id"]
    name = farm_list.get("name") or "?"
    village_id = farm_list.get("village_id")
    village_key = str(village_id or "")
    own_slots = [slot for slot in slots if str(slot.get("list_id")) == str(list_id)]
    # A list with rows and none switched on is not in use. Do not clear it or start it.
    if own_slots and not list_has_active(own_slots):
        print(f"patrol skip {name} no active row", flush=True)
        return {
            "follow": False,
            "sent": [],
            "stopped": [],
            "left_page": False,
            "inactive": True,
            "pending": False,
            "waiting": False,
        }
    known = (patrol.get("villages") or {}).get(village_key) or {}
    tribe = known.get("tribe") if known.get("tribe") in UNITS else None
    needs_tribe = tribe is None and any(patrol_action(slot, patrol) != "none" for slot in own_slots)
    if needs_tribe and village_id:
        learned_now = learn_village(page, village_id)
        left_page = True
        if learned_now.get("player"):
            remember_villages(patrol, learned_now["player"])
        learned = (patrol.get("villages") or {}).get(village_key) or {}
        tribe = learned.get("tribe") if learned.get("tribe") in UNITS else learned_now.get("tribe")
        if tribe not in UNITS:
            tribe = None
        print(
            f"patrol village {learned.get('name') or learned_now.get('name') or farm_list.get('village') or '?'} "
            f"id={village_key} tribe={tribe} {TRIBE_NAMES.get(tribe, '')} {learned_now.get('reason') or ''}".rstrip(),
            flush=True,
        )
    # One 11-minute cycle sends every farm list of this village once. The 200s do not come back in that window.
    active_slots = [
        slot
        for slot in slots
        if slot.get("active") and str(slot.get("village_id") or "") == village_key
    ]
    paused = patrol.setdefault("paused", {})
    for slot in own_slots:
        slot["list_name"] = name
        key = target_key(list_id, slot["x"], slot["y"])
        if key in paused and slot.get("troops") and target_kind(slot) != "other":
            action = "send"
        else:
            action = patrol_action(slot, patrol, tribe, time.time())
        if action == "none":
            continue
        if action == "wait":
            # A red row stays on only after a clear opened it. Do not turn an off row back on.
            waiting = True
            record = (patrol.get("sent") or {}).get(key) or {}
            if slot.get("active") and record.get("cycling") and slot.get("slot_id") is not None:
                to_open.append({"list_id": list_id, "slot_id": slot["slot_id"], "x": slot["x"], "y": slot["y"]})
            continue
        key = target_key(list_id, slot["x"], slot["y"])
        if action == "stop":
            if left_page:
                open_farm_lists(page)
                left_page = False
            turned_off = False
            if slot.get("slot_id") is not None:
                turned_off = deactivate_slot(page, list_id, slot["slot_id"])
            patrol["failed"][key] = time.time()
            _save_patrol(patrol)
            stopped.append({"name": name, "x": slot["x"], "y": slot["y"], "off": turned_off})
            print(
                f"patrol stop {name} {slot['x']}|{slot['y']} "
                f"not oasis name={slot.get('target_name') or '-'} off={turned_off}",
                flush=True,
            )
            continue
        if tribe not in UNITS:
            print(f"patrol failed {name} {slot['x']}|{slot['y']} village tribe unknown", flush=True)
            continue
        if village_key not in budgets:
            unit, count, tribe_name, unit_name = clear_choice(patrol, tribe)
            village_name = (known.get("name") if isinstance(known, dict) else "") or farm_list.get("village") or village_key
            farm_troops = wave_need(active_slots)
            unread_rows = sum(1 for slot in active_slots if not slot.get("troops"))
            learned_now = learn_village(page, village_id) if village_id else {}
            left_page = True
            if learned_now.get("player"):
                remember_villages(patrol, learned_now["player"])
            if learned_now.get("tribe") in UNITS:
                tribe = learned_now["tribe"]
                unit, count, tribe_name, unit_name = clear_choice(patrol, tribe)
            home = _home_troops(page) if village_id else {}
            counted = clearing_budget(home, farm_troops, unit, count)
            if unread_rows:
                counted = {**counted, "waves": 0}
            village_name = learned_now.get("name") or village_name
            info = {
                "waves": counted["waves"],
                "count": count,
                "unit": unit,
                "village": village_name,
                "unit_name": unit_name,
                "tribe_name": tribe_name,
                "farm": int(farm_troops.get(unit) or 0),
                "need": farm_troops,
                "home": home,
            }
            patrol.setdefault("allowance", {})[village_key] = {
                "waves": info["waves"],
                "farm": info["farm"],
            }
            _save_patrol(patrol)
            print(
                f"patrol reserve {village_name} {unit_name} home={counted['home']} "
                f"farm={info['farm']} unread_rows={unread_rows} waves={info['waves']}",
                flush=True,
            )
            budgets[village_key] = info
        budget = budgets[village_key]
        if key in paused and not can_resume_row(
            budget.get("home") or {},
            budget.get("need") or {},
            slot.get("troops") or {},
            str(budget["unit"]),
            int(budget["count"]),
        ):
            continue
        if budget.get("closed") or int(budget.get("waves") or 0) <= 0:
            if not budget.get("closed"):
                print(f"patrol budget {budget['village']} no more 200-waves", flush=True)
                budget["closed"] = True
            continue
        if before_clear is not None and before_clear() is False:
            print(f"patrol defer {name} send the farm list before the next 200", flush=True)
            break
        result = send_clear(
            page,
            village_id=slot.get("village_id") or village_id,
            x=int(slot["x"]),
            y=int(slot["y"]),
            patrol=patrol,
            need={str(budget["unit"]): int(budget.get("farm") or 0)},
            committed=committed.get(village_key) or {},
        )
        left_page = True
        if result.get("player"):
            remember_villages(patrol, result["player"])
        if not result.get("ok"):
            print(
                f"patrol {'hold' if result.get('held') else 'failed'} {name} {slot['x']}|{slot['y']} "
                f"{result.get('reason')} tribe={result.get('tribe')} unit={result.get('unit')}",
                flush=True,
            )
            if result.get("held"):
                budget["closed"] = True
            continue
        budget["waves"] = int(budget.get("waves") or 0) - 1
        patrol.setdefault("allowance", {})[village_key] = {
            "waves": budget["waves"],
            "farm": int(budget.get("farm") or 0),
        }
        if key in paused:
            paused.pop(key, None)
            print(f"patrol resume {name} {slot['x']}|{slot['y']} clear then open", flush=True)
        sent_at = time.time()
        patrol["sent"][key] = {
            "at": sent_at,
            "raid_at": slot.get("raid_at") or "",
            "unit": result.get("unit"),
            "count": result.get("count"),
            "tribe": result.get("tribe"),
            "village_id": slot.get("village_id") or village_id,
            "distance": slot.get("distance"),
            "troops": slot.get("troops") or {},
            "cycling": True,
        }
        if result.get("clear_arrive"):
            patrol["sent"][key]["clear_arrive"] = result["clear_arrive"]
        else:
            stamp_clear_arrival(
                patrol["sent"][key],
                sent_at,
                slot.get("distance"),
                result.get("tribe"),
                result.get("unit"),
            )
        bag = committed.setdefault(village_key, {})
        sent_unit = str(result.get("unit") or "")
        bag[sent_unit] = int(bag.get(sent_unit) or 0) + int(result.get("count") or 0)
        if slot.get("slot_id") is not None:
            to_open.append({
                "list_id": list_id,
                "slot_id": slot["slot_id"],
                "x": slot["x"],
                "y": slot["y"],
                "fresh": True,
            })
        _save_patrol(patrol)
        follow = True
        sent_now.append(
            {
                "name": name,
                "x": slot["x"],
                "y": slot["y"],
                "unit": result.get("unit_name"),
                "count": result.get("count"),
                "tribe": result.get("tribe_name"),
            }
        )
        print(
            f"patrol sent {result.get('tribe_name')} {result.get('unit_name')} "
            f"x{result.get('count')} {name} {slot['x']}|{slot['y']} red sword, farm list next",
            flush=True,
        )
    return {
        "follow": follow,
        "sent": sent_now,
        "stopped": stopped,
        "left_page": left_page,
        "inactive": False,
        "pending": pending,
        "waiting": waiting,
        "activate": to_open,
    }


def _confirm_outgoing(page, slots: list, patrol: dict) -> None:
    """Look at the rally point once and record which clears actually left."""
    sent = patrol.get("sent") or {}
    pending = [key for key, record in sent.items() if not record.get("checked")]
    if not pending:
        return
    list_village = {}
    for slot in slots:
        list_village[str(slot.get("list_id"))] = slot.get("village_id")
    by_village: dict = {}
    for key in pending:
        parts = str(key).split(":")
        if len(parts) != 3:
            continue
        try:
            x, y = int(parts[1]), int(parts[2])
        except ValueError:
            continue
        by_village.setdefault(list_village.get(parts[0]), []).append((key, x, y))
    for village_id, items in by_village.items():
        marks = outgoing_marks(page, village_id, [(x, y) for _, x, y in items]) if village_id else set()
        for key, x, y in items:
            record = sent.get(key) or {}
            record["checked"] = time.time()
            record["out"] = (x, y) in marks
            sent[key] = record
            slot = next(
                (
                    item
                    for item in slots
                    if int(item.get("x")) == x and int(item.get("y")) == y and str(item.get("list_id")) == key.split(":")[0]
                ),
                {},
            )
            print(
                f"patrol outgoing {'yes' if record['out'] else 'no'} {x}|{y} village={village_id} "
                f"running={slot.get('running')} moving={slot.get('is_running')} active={slot.get('active_state')}",
                flush=True,
            )
    _save_patrol(patrol)


def start_due_farm_lists(
    page,
    *,
    last_sent: dict | None = None,
    next_due: dict | None = None,
    patrol: dict | None = None,
    now: float | None = None,
) -> dict:
    """Start each farm list whose own 9–11 minute clock has arrived."""
    now = time.time() if now is None else now
    last_sent = {str(key): float(value) for key, value in (last_sent or {}).items()}
    updated_next_due = {str(key): float(value) for key, value in (next_due or {}).items()}
    for key, sent in last_sent.items():
        if key not in updated_next_due:
            updated_next_due[key] = float(sent) + next_gap_seconds()
    open_farm_lists(page)
    try:
        page.screenshot(path="/tmp/farm-round.png", full_page=False)
    except Exception:
        pass
    lists = list_farm_lists(page)
    lists.sort(key=lambda item: updated_next_due.get(str(item["id"]), 0))
    started = []
    skipped = []
    raids_sent = 0
    deactivated = 0
    updated_last_sent = dict(last_sent)
    patrol_state = normalize_patrol(patrol)
    player = read_player(page)
    remember_villages(patrol_state, player)
    red_slots = red_sword_slots(page)
    before_red = sum(1 for slot in red_slots if str(slot.get("icon")) == "3")
    print(
        f"patrol dom rows={len(red_slots)} red {before_red} -> {before_red} classes={{}}",
        flush=True,
    )
    icons: dict[str, int] = {}
    for slot in red_slots:
        label = str(slot.get("icon") or "-")
        icons[label] = icons.get(label, 0) + 1
    tribe_counts = {}
    for info in (patrol_state.get("villages") or {}).values():
        label = TRIBE_NAMES.get(info.get("tribe"), "未知")
        tribe_counts[label] = tribe_counts.get(label, 0) + 1
    print(
        f"patrol account={patrol_state.get('account_tribe')} "
        f"{TRIBE_NAMES.get(patrol_state.get('account_tribe'), '?')} "
        f"villages={tribe_counts} fields={player.get('sample_keys')} "
        f"slots={len(red_slots)} icons={icons}",
        flush=True,
    )
    active_states: dict[str, int] = {}
    for slot in red_slots:
        label = str(slot.get("active_state") or "?")
        active_states[label] = active_states.get(label, 0) + 1
    sample = next((slot for slot in red_slots if slot.get("keys")), None)
    with_troops = sum(1 for slot in red_slots if slot.get("troops"))
    off_red = [slot for slot in red_slots if slot.get("active_state") == "off" and str(slot.get("icon")) == "3"]
    on_red = [slot for slot in red_slots if slot.get("active_state") == "on" and str(slot.get("icon")) == "3"]
    by_village: dict[str, int] = {}
    for slot in off_red:
        vid = str(slot.get("village_id") or "")
        by_village[vid] = by_village.get(vid, 0) + 1
    villages = patrol_state.get("villages") or {}
    parts = []
    for vid, count in sorted(by_village.items(), key=lambda item: -item[1]):
        info = villages.get(vid) or {}
        parts.append(f"{info.get('name') or vid}:{TRIBE_NAMES.get(info.get('tribe'), '?')}={count}")
    print(
        f"patrol red-off={len(off_red)} red-on={len(on_red)} by {', '.join(parts)}",
        flush=True,
    )
    shown = next((slot for slot in red_slots if slot.get("active") and slot.get("troops")), None)
    if shown:
        print(
            f"patrol targets {active_states} troop_rows={with_troops} "
            f"wave {shown.get('x')}|{shown.get('y')} {shown.get('troops')}",
            flush=True,
        )
    watch = {
        (87, 161), (118, 189), (109, 147), (113, 150), (114, 151), (125, 165),
        (107, 118), (122, 86), (167, 152), (164, 166), (164, 164), (143, 138), (141, 130),
    }
    for slot in red_slots:
        try:
            point = (int(slot.get("x")), int(slot.get("y")))
        except (TypeError, ValueError):
            continue
        if point not in watch:
            continue
        print(
            f"patrol spot {point[0]}|{point[1]} icon={slot.get('icon')} "
            f"active={slot.get('active_state')} running={slot.get('running')} "
            f"raid={slot.get('raid_fields')}",
            flush=True,
        )
    due_ids = {
        str(item["id"])
        for item in lists
        if farm_list_due(item, last_sent, updated_next_due)
    }
    committed: dict[str, dict] = {}
    budgets: dict[str, dict] = {}
    clear_due = troop_check_due(patrol_state, now)
    if clear_due:
        patrol_state["checked_at"] = now
        _save_patrol(patrol_state)
        print(f"patrol troop check, next in {TROOP_CHECK_SECONDS}s", flush=True)
    patrol_sent = []
    patrol_stopped = []
    clicked_ids: set[str] = set()
    hold_until: dict[str, float] = {}
    refused: set[str] = set()

    def _click_listed(target_list, follow_outcome) -> None:
        """Press Start. A list already clicked in this pass is left alone."""
        list_key = str(target_list["id"])
        if list_key in clicked_ids or list_key in refused or time.time() < hold_until.get(list_key, 0):
            return
        own = [slot for slot in red_slots if str(slot.get("list_id")) == list_key]
        if own and not list_has_active(own):
            return
        list_name = target_list.get("name") or "?"
        sent_age = None if list_key not in updated_last_sent else time.time() - float(updated_last_sent[list_key])
        must_send = sent_age is not None and sent_age >= MAX_GAP_SECONDS
        opened_ids = {
            str(item.get("slot_id"))
            for item in ((follow_outcome or {}).get("activate") or [])
        }
        blocked = False
        for slot in own:
            slot["list_name"] = list_name
            if str(slot.get("icon")) != "3" or slot.get("slot_id") is None:
                continue
            if str(slot.get("slot_id")) in opened_ids or slot.get("active_state") == "off":
                continue
            turned_off = deactivate_slot(page, int(target_list["id"]), slot["slot_id"])
            print(
                f"patrol keep off {list_name} {slot['x']}|{slot['y']} red row off={turned_off}",
                flush=True,
            )
            if not turned_off and target_kind(slot) != "other":
                blocked = True
        if blocked:
            refused.add(list_key)
            hold_until[list_key] = time.time() + 90
            print(f"farm {list_name} id={list_key} red row still on, not started", flush=True)
            return
        try:
            wrapper = page.locator(f'.farmListWrapper:has([data-list="{target_list["id"]}"])')
            button = wrapper.locator(".farmListHeader button.startFarmList")
            if button.count() == 0:
                skipped.append({"farm_list": target_list, "reason": "start button missing"})
                print(f"farm {list_name} id={list_key} missing button age={sent_age}", flush=True)
                return
            disabled = _is_disabled(button)
            count = _start_count(button)
            if count is None or count == 0:
                skipped.append({"farm_list": target_list, "reason": "empty"})
                updated_next_due[list_key] = time.time() + MAX_GAP_SECONDS
                clicked_ids.add(list_key)
                if must_send:
                    print(f"farm {list_name} id={list_key} empty, nothing to send", flush=True)
                return
            if disabled:
                print(f"farm {list_name} id={list_key} disabled count={count} age={sent_age} sending", flush=True)
            send = _click_and_count_raids(
                page,
                button,
                response_timeout=4_000 if disabled else 20_000,
            )
            if send.get("raids_sent", 0) <= 0 and disabled:
                skipped.append({"farm_list": target_list, "reason": "disabled"})
                print(f"farm {list_name} id={list_key} disabled click sent nothing", flush=True)
                return
            sent_at = time.time()
            gap = _remember_gap(updated_next_due, list_key, sent_at)
            updated_last_sent[list_key] = sent_at
            clicked_ids.add(list_key)

            def _store_clocks(data, sent=dict(updated_last_sent), nxt=dict(updated_next_due)):
                data["automations"]["farm_list"]["last_sent"] = {
                    str(item_key): float(item_value) for item_key, item_value in sent.items()
                }
                data["automations"]["farm_list"]["next_due"] = {
                    str(item_key): float(item_value) for item_key, item_value in nxt.items()
                }

            update(_store_clocks)
            nonlocal raids_sent
            raids_sent += send.get("raids_sent", 0)
            started.append(
                {
                    "farm_list": target_list,
                    "raids_sent": send.get("raids_sent", 0),
                    "reason": send.get("reason"),
                    "last_sent": sent_at,
                    "gap_seconds": gap,
                }
            )
            print(f"farm {list_name} sent age={sent_age} next={gap}s", flush=True)
            _pause_unsent(patrol_state, target_list, own, send, page, count)
            _stamp_followed(
                patrol_state,
                (follow_outcome or {}).get("activate"),
                red_slots,
                sent_at,
                send.get("arrivals"),
            )
            page.wait_for_timeout(random.randint(300, 900))
        except Exception as error:
            skipped.append({"farm_list": target_list, "reason": "click timeout"})
            print(f"farm {list_name} id={list_key} click skipped: {type(error).__name__}", flush=True)

    send_now: set[str] = set()

    def _flush_near_cap() -> None:
        """Click any list that has reached 10 minutes before more row work."""
        for pending in lists:
            pending_key = str(pending["id"])
            sent_at = updated_last_sent.get(pending_key)
            if sent_at is None:
                continue
            if time.time() - float(sent_at) >= SEND_BY_SECONDS:
                _click_listed(pending, None)

    for farm_list in lists:
        key = str(farm_list["id"])
        follow = False
        outcome = {"inactive": False, "sent": [], "stopped": [], "left_page": False}
        _flush_near_cap()

        def _before_clear(list_key=key) -> bool:
            _flush_near_cap()
            sent_at = updated_last_sent.get(list_key)
            if sent_at is not None and time.time() - float(sent_at) >= MIN_GAP_SECONDS:
                send_now.add(list_key)
                return False
            return True

        if patrol_state["enabled"]:
            outcome = _patrol_list(
                page,
                farm_list,
                red_slots,
                patrol_state,
                due_ids=due_ids,
                committed=committed,
                budgets=budgets,
                clear_due=clear_due,
                before_clear=_before_clear,
            )
            follow = outcome["follow"]
            patrol_sent.extend(outcome["sent"])
            patrol_stopped.extend(outcome["stopped"])
            if outcome["sent"] or outcome["stopped"] or outcome.get("left_page") or outcome.get("activate"):
                open_farm_lists(page)
            for item in outcome.get("activate") or []:
                opened = activate_slot(page, int(item["list_id"]), item["slot_id"])
                print(f"patrol open {item['x']}|{item['y']} {opened}", flush=True)
        if outcome.get("inactive"):
            skipped.append({"farm_list": farm_list, "reason": "inactive"})
            print(f"farm {farm_list.get('name') or '?'} id={key} inactive, no clear and no restart", flush=True)
            continue
        if key in clicked_ids:
            continue
        if key not in send_now and not follow and not farm_list_due(farm_list, updated_last_sent, updated_next_due):
            skipped.append(
                {
                    "farm_list": farm_list,
                    "reason": "not due",
                    "last_sent": updated_last_sent.get(key),
                }
            )
            continue
        _click_listed(farm_list, outcome)

    result = {
        "started": bool(started),
        "raids_sent": raids_sent,
        "deactivated": deactivated,
        "lists_started": started,
        "lists_skipped": skipped,
        "last_sent": updated_last_sent,
        "next_due": updated_next_due,
        "patrol": patrol_state,
        "patrol_sent": patrol_sent,
        "patrol_stopped": patrol_stopped,
        "farm_lists": lists,
    }
    reasons: dict[str, int] = {}
    for item in skipped:
        reason = item.get("reason") or "?"
        reasons[reason] = reasons.get(reason, 0) + 1
    on_page = {str(item["id"]) for item in lists}
    missing = [key for key in last_sent if key not in on_page and (time.time() - float(last_sent[key])) >= MAX_GAP_SECONDS]
    if missing:
        print(f"farm overdue missing from page {missing}", flush=True)
    print(
        f"farm round started={len(started)} raids={raids_sent} skipped={reasons}",
        flush=True,
    )
    if not started:
        if skipped and all(item.get("reason") == "not due" for item in skipped):
            result["reason"] = "nothing due"
        elif skipped:
            result["reason"] = skipped[0].get("reason") or "nothing started"
        else:
            result["reason"] = "no farm list"
    return result


def start_all_farm_lists(page) -> dict:
    """Start every list as if none were sent yet (all due)."""
    return start_due_farm_lists(page, last_sent={}, now=time.time())
