"""Farm list. Check Gold Club, list farm lists, and start them."""

import random
import re
import time
from contextlib import contextmanager

from travian.browser import WAIT_FOR_TIMEOUT_MS
from travian.browser_scheduler import ui_operation as _scheduled_ui_operation
from travian.config import SERVER
from travian.modules.buildings import list_buildings
from travian.modules.farm_rules import (
    CAVALRY,
    CLEAR_COUNT,
    CLEAR_UNIT,
    COLOR_LABEL,
    FOLLOW_CHECK_RETRY_SECONDS,
    FOLLOW_MARGIN_SECONDS,
    PLAN_INTERVAL_SECONDS,
    REOPEN_RETRY_SECONDS,
    clear_demand,
    SMITHY_LEVEL_MAX_AGE_SECONDS,
    SPEED_MAX_AGE_SECONDS,
    TOURNAMENT_FREE_FIELDS,
    TOURNAMENT_LEVEL_MAX_AGE_SECONDS,
    Alerts,
    classify_list,
    is_holding_list_name,
    is_oasis_list,
    clear_wave,
    clear_wave_speed,
    slowest_cavalry,
    follow_delay_until,
    farm_row_action,
    grace_status,
    note_manual_reopens,
    measured_speed_factor,
    merge_clocks,
    normalize_rules,
    oasis_row_action,
    one_way_seconds,
    open_grace,
    can_reuse_clearing_wave,
    outbound_clearing_wave,
    ownership_match,
    parse_ownership_notice,
    plan_village,
    substitute_fits,
    record_clearing_wave,
    record_row_opened,
    refused_close_count,
    refused_deficit,
    position_link,
    prune_rules,
    rainbow_units,
    record_sent,
    remember_smithy,
    remember_speed,
    row_key,
    slot_color,
    sword_event_mark,
    sword_event_seen,
    slowest_speed,
    smithy_inputs,
    speed_inputs,
    start_grace,
    unit_label,
    village_inflight_troops,
    disabled_farm_list_ids,
)
from travian.modules.farm_send import LANE, SendLane, arrivals_by_key, send_round, send_rows
from travian.modules.oasis_combat import (
    CLEAR_MAX_COUNT,
    CLEAR_MIN_COUNT,
    STAGE2_MAX_LOSS_RATE,
    UNIT_STATS,
    animals_signature,
    format_animals_zh,
    oasis_wave_is_fragile,
    oasis_wave_is_unsafe,
    read_oasis_animals,
    read_smithy_levels,
    simulate_oasis_clear,
    solve_oasis_clear,
)
from travian.modules.patrol import (
    outgoing_raid_to,
    UNITS,
    _goto,
    _home_troops,
    learn_village,
    normalize_patrol,
    read_player,
    red_sword_slots,
    remember_villages,
    send_clear_wave,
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


# Planned (optional) oasis reopens still waiting for a clearing wave after this long go back to the manager.
CLEAR_PLANNED_MAX_AGE = 3 * 3600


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


FARM_LIST_OPEN_TIMEOUT_MS = 35_000


def _wait_farm_list_container(page, timeout_ms: int = FARM_LIST_OPEN_TIMEOUT_MS) -> bool:
    """Wait for the rally-point farm-list container, tolerating slow headless Linux hydration."""
    try:
        page.locator("#rallyPointFarmList").wait_for(timeout=timeout_ms)
        return True
    except Exception:
        pass
    try:
        if page.locator("#rallyPointFarmList").count() > 0 or page.locator(".farmListWrapper").count() > 0:
            return True
    except Exception:
        pass
    return False


def _farm_list_ready(page) -> bool:
    if not _wait_farm_list_container(page, timeout_ms=20_000):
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
    for attempt in range(2):
        try:
            _goto(page, url)
        except Exception as exc:
            if "interrupted by another navigation" in str(exc).lower():
                page.wait_for_timeout(800)
                _goto(page, url)
            else:
                raise
        if _wait_farm_list_container(page, FARM_LIST_OPEN_TIMEOUT_MS):
            return
        if attempt == 0:
            page.wait_for_timeout(1_500)
    raise RuntimeError(f"farm list page missing at {page.url}")


def open_farm_lists(page, fresh: bool = False) -> None:
    """Open the rally-point farm-list tab. The old build.php?id=39 link now returns to the village.

    fresh=True loads the page again even when it is open, so the viewData script
    (rows, on/off state and last-raid icons) is current.
    """
    if not fresh and page.locator("#rallyPointFarmList").count():
        return
    if not gold_club_activated(page):
        raise RuntimeError("Gold Club is not activated")
    for attempt in range(2):
        try:
            _goto(page, f"{SERVER}/building?id=16&tt=99")
        except Exception as exc:
            if "interrupted by another navigation" in str(exc).lower():
                page.wait_for_timeout(800)
                _goto(page, f"{SERVER}/building?id=16&tt=99")
            else:
                raise
        if _wait_farm_list_container(page, FARM_LIST_OPEN_TIMEOUT_MS):
            print(f"farm list opened via {page.url}", flush=True)
            return
        if attempt == 0:
            page.wait_for_timeout(1_500)
    try:
        page.screenshot(path="/tmp/farm-open-fail.png", full_page=False)
    except Exception:
        pass
    raise RuntimeError(f"farm list page missing at {page.url}")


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


def lists_missing_rows(lists: list, slots: list) -> list:
    """Lists whose page data holds fewer rows than the list says it has (slotsAmount).

    A list the page data leaves out entirely reads as 0 rows, and nothing ever sends it.
    """
    have: dict[str, int] = {}
    for slot in slots:
        key = str(slot.get("list_id"))
        have[key] = have.get(key, 0) + 1
    missing = []
    for item in lists:
        want = int(item.get("slots") or 0)
        if want > have.get(str(item["id"]), 0):
            missing.append(item)
    return missing


def fill_missing_rows(page, lists: list, slots: list) -> list:
    """Read the drawn rows of lists the page data did not fully include, and add them."""
    for item in lists_missing_rows(lists, slots):
        lid = str(item["id"])
        have = sum(1 for slot in slots if str(slot.get("list_id")) == lid)
        try:
            visible = _visible_list_rows(page, item)
        except Exception as error:
            print(f"farm list {item.get('name')} id={lid} rows unread ({type(error).__name__})", flush=True)
            continue
        slots = merge_visible_rows(slots, visible)
        now = sum(1 for slot in slots if str(slot.get("list_id")) == lid)
        active = sum(1 for slot in slots if str(slot.get("list_id")) == lid and slot.get("active"))
        print(
            f"farm list filled {item.get('name')} id={lid} data={have} of {item.get('slots')} "
            f"drawn={len(visible)} rows={now} active={active}",
            flush=True,
        )
    return slots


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
                # Drawn rows do not show in-flight waves; unknown must not count as "none running".
                "running_known": False,
                "target_name": "oasis" if row.get("oasis") else str(row.get("target_name") or ""),
            }
            if row.get("natar") and "natars" not in slot["target_name"].lower():
                slot["target_name"] = f"{slot['target_name']} Natars".strip()
            if not row.get("oasis") and slot["target_name"]:
                slot["is_oasis"] = False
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
                only_losses: Boolean(farmList.onlyLosses),
                sort_index: farmList.sortIndex ?? null,
            }));
        }"""
    )
    from travian.modules import target_admission
    if isinstance(raw, list):
        target_admission.remember([r for r in raw if isinstance(r, dict)], [])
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
    # Travian T4.6 context menus close on outside click, not always on Escape;
    # never wait 10,000ms (WAIT_FOR_TIMEOUT_MS) here.
    try:
        page.locator("body").click(position={"x": 5, "y": 5}, force=True, timeout=800)
    except Exception:
        pass
    if wrapper.count() == 0:
        return
    try:
        page.keyboard.press("Escape")
        wrapper.first.wait_for(state="hidden", timeout=300)
    except Exception:
        pass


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
    try:
        toggle.first.evaluate("el => el.click()")
    except Exception:
        toggle.first.click(timeout=WAIT_FOR_TIMEOUT_MS)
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


@_scheduled_ui_operation
def activate_slot(page, list_id: int, slot_id) -> bool:
    """Turn one switched-off farm-list row back on if the central admission policy allows it."""
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("activate"):
        return False
    from travian.modules import target_admission
    if not target_admission.slot_write_allowed(page, list_id, slot_id, "open"):
        return False
    from travian.modules import troop_gateway
    troop_gateway._local.replacement = None
    if not troop_gateway.activation_allowed(page, int(list_id), slot_id):
        return False
    replacement = troop_gateway.last_replacement(list_id, slot_id)
    if replacement is not None:
        slot_id = replacement
    if not _ensure_farm_list_expanded(page, int(list_id)):
        return False
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        from travian.modules.farm_list_ui import scroll_slot_into_dom
        scroll_slot_into_dom(page, int(list_id), slot_id)
    if row.count() == 0:
        return False
    if "disabled" not in ((row.first.get_attribute("class") or "").split()):
        return True
    from travian.modules.farm_list_ui import context_menu_entry_dom_click, slot_menu_dom_click

    _dismiss_context_menu(page)
    menu = row.first.locator("td.openContextMenu a")
    if menu.count() == 0:
        return False
    if not slot_menu_dom_click(page, slot_id):
        try:
            menu.first.click(timeout=min(WAIT_FOR_TIMEOUT_MS, 2_000), force=True)
        except Exception:
            try:
                menu.first.evaluate("el => el.click()")
            except Exception:
                return False
    act_sel = ".contextMenuWrapper button.entry.activate"
    button = page.locator(act_sel)
    clicked_act = False
    for poll_i in range(15):
        if context_menu_entry_dom_click(page, act_sel):
            clicked_act = True
            break
        if button.count() > 0:
            break
        if poll_i < 14:
            page.wait_for_timeout(60)
    if not clicked_act:
        if button.count() == 0:
            _dismiss_context_menu(page)
            return False
        if not context_menu_entry_dom_click(page, act_sel):
            try:
                button.first.click(timeout=min(WAIT_FOR_TIMEOUT_MS, 2_000), force=True)
            except Exception:
                try:
                    button.first.evaluate("el => el.click()")
                except Exception:
                    return False
    enabled = page.locator(f'tr.slot:not(.disabled):has(input[data-slot-id="{slot_id}"])')
    try:
        enabled.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        return False
    return True


def planner_reopen_rows(page, reopens: list[dict], current_slots: list[dict], policy, *, max_actions: int) -> tuple[list, list]:
    """Execute the planner's non-oasis reopen decisions; every target is re-evaluated first."""
    opened, errors = [], []
    index = {(str(s.get("list_id")), str(s.get("slot_id"))): s for s in current_slots or []}
    for d in reopens:
        if len(opened) >= max_actions:
            break
        cur = index.get((str(d["list_id"]), str(d["slot_id"])))
        if cur is None or cur.get("active"):
            continue
        label = f"{d['list_name']}@{d.get('source_village') or d.get('source_village_id')} {d['x']}|{d['y']}"
        # A list with no active row was closed whole by the village manager. Opening one row
        # would mix active and inactive rows; the manager reopens the whole list instead.
        if not any(
            s.get("active") for s in current_slots or [] if str(s.get("list_id")) == str(d["list_id"])
        ):
            errors.append(f"reopen_deferred_whole_list_closed:{label}")
            continue
        verdict = policy.slot(cur, "open")
        if verdict.blocked:
            errors.append(f"reopen_denied:{label}:{verdict.reason}")
            continue
        if activate_slot(page, int(d["list_id"]), d["slot_id"]):
            opened.append(f"{label} reason={d['reason']}")
            print(f"farm planner reopened {label} reason={d['reason']} {d.get('detail') or ''}", flush=True)
        else:
            errors.append(f"reopen:{label}")
    return opened, errors


def _slot_is_off(page, slot_id) -> bool:
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        return False
    return "disabled" in ((row.first.get_attribute("class") or "").split())


@_scheduled_ui_operation
def deactivate_slot(page, list_id: int, slot_id) -> str:
    """Turn off one farm-list row.

    Returns "closed" when this call switched it off, "already" when the row was
    already off, and "" when it could not be switched off.
    """
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("deactivate"):
        return ""
    global LAST_CLOSE_FAIL
    LAST_CLOSE_FAIL = ""
    if not _ensure_farm_list_expanded(page, int(list_id)):
        LAST_CLOSE_FAIL = "list_not_expanded"
        return ""
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        LAST_CLOSE_FAIL = "row_missing"
        return ""
    result = _deactivate_row(page, row.first)
    if result is None:
        return ""
    return "already" if result.get("already") else "closed"


# Why the last deactivate_slot call failed, for the log.
LAST_CLOSE_FAIL = ""


def _close_fail(reason: str) -> None:
    global LAST_CLOSE_FAIL
    LAST_CLOSE_FAIL = reason


def _deactivate_row(page, row) -> dict | None:
    slot_id = _slot_id(row)
    if not slot_id:
        _close_fail("no_slot_id")
        return None
    if "disabled" in ((row.get_attribute("class") or "").split()):
        return {"slot_id": slot_id, "already": True}

    from travian.modules.farm_list_ui import context_menu_entry_dom_click, slot_menu_dom_click

    _dismiss_context_menu(page)
    menu = row.locator("td.openContextMenu a")
    if menu.count() == 0:
        _close_fail("no_menu")
        return None
    if not slot_menu_dom_click(page, slot_id):
        try:
            menu.first.scroll_into_view_if_needed(timeout=1_000)
        except Exception:
            pass
        try:
            menu.first.click(timeout=min(WAIT_FOR_TIMEOUT_MS, 2_000), force=True)
        except Exception as error:
            try:
                menu.first.evaluate("el => el.click()")
            except Exception:
                _close_fail(f"menu_click:{type(error).__name__}")
                return None

    deact_sel = ".contextMenuWrapper button.entry.deactivate"
    button = page.locator(deact_sel)
    clicked_deact = False
    for poll_i in range(18):
        if context_menu_entry_dom_click(page, deact_sel):
            clicked_deact = True
            break
        if button.count() > 0:
            break
        if poll_i < 17:
            page.wait_for_timeout(60)
    if not clicked_deact:
        if button.count() == 0:
            try:
                slot_menu_dom_click(page, slot_id)
                button.first.wait_for(state="visible", timeout=min(WAIT_FOR_TIMEOUT_MS, 1_500))
            except Exception:
                pass
        if button.count() == 0:
            entries = page.locator(".contextMenuWrapper button.entry")
            try:
                names = ",".join((entries.nth(i).get_attribute("class") or "") for i in range(min(entries.count(), 6)))
            except Exception:
                names = "?"
            _close_fail(f"no_deactivate_entry[{names}]")
            _dismiss_context_menu(page)
            return None
        if not context_menu_entry_dom_click(page, deact_sel):
            try:
                button.first.click(timeout=min(WAIT_FOR_TIMEOUT_MS, 2_000), force=True)
            except Exception as error:
                try:
                    button.first.evaluate("el => el.click()")
                except Exception:
                    _close_fail(f"deactivate_click:{type(error).__name__}")
                    return None

    disabled = page.locator(f'tr.slot.disabled:has(input[data-slot-id="{slot_id}"])')
    try:
        disabled.wait_for(timeout=WAIT_FOR_TIMEOUT_MS)
    except Exception:
        _close_fail("not_disabled_after_click")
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


def start_farm_list(page, *, list_id: int | None = None, name: str | None = None, index: int = 0) -> dict:
    """Retired: routine farm-list sends use only the scheduled Start all."""
    return {"started": False, "raids_sent": 0, "reason": "per-list sending retired; use Start all"}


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


refused_handled: set[str] = set()


def _refresh_clocks_from_store(state: dict) -> None:
    """Merge send-lane clocks persisted since round start so planning matches live home troops."""
    try:
        from travian.store import load as _store_load
        data = _store_load()
        current = (((data or {}).get("automations") or {}).get("farm_list") or {}).get("rules") or {}
    except Exception:
        return
    if not isinstance(current, dict):
        return
    clocks = merge_clocks(current, state)
    state["row_sent"] = clocks["row_sent"]
    state["row_target"] = clocks["row_target"]
    state["row_sends"] = clocks["row_sends"]
    state["meta"] = clocks["meta"]


def _save_rules_now(state: dict) -> None:
    """Write the check lane's rules state without undoing what the send lane wrote meanwhile."""

    def mutate(data):
        auto = data["automations"]["farm_list"]
        current = auto.get("rules") or {}
        clocks = merge_clocks(current, state)
        out = dict(state)
        out["row_sent"] = clocks["row_sent"]
        out["row_target"] = clocks["row_target"]
        out["row_sends"] = clocks["row_sends"]
        out["meta"] = clocks["meta"]
        grace = dict(state.get("grace") or {})
        for key, theirs in (current.get("grace") or {}).items():
            mine = grace.get(key)
            if mine is None:
                continue
            newer = float(theirs.get("sent_at") or 0) > float(mine.get("sent_at") or 0)
            if newer or (mine.get("pending") and not theirs.get("pending")):
                grace[key] = theirs
        out["grace"] = grace
        # Refused marks: keep ones the send lane wrote meanwhile, drop the ones this round handled.
        marks = dict(current.get("refused_rows") or {})
        marks.update({k: v for k, v in (state.get("refused_rows") or {}).items() if k not in marks})
        for key in refused_handled:
            marks.pop(key, None)
        out["refused_rows"] = marks
        # Preserve bad-sword closes and notifications written by the send lane mid-round.
        merged_notified = dict(current.get("notified") or {})
        merged_notified.update(state.get("notified") or {})
        out["notified"] = merged_notified
        merged_closed = dict(state.get("closed") or {})
        opened_map = state.get("row_opened_at") or {}
        for key, theirs in (current.get("closed") or {}).items():
            if not isinstance(theirs, dict):
                continue
            theirs_at = float(theirs.get("at") or 0)
            opened_at = float(opened_map.get(key) or 0)
            mine = merged_closed.get(key)
            if mine is None:
                if theirs_at > opened_at:
                    merged_closed[key] = theirs
            elif isinstance(mine, dict) and theirs_at > float(mine.get("at") or 0):
                merged_closed[key] = theirs
        out["closed"] = merged_closed
        # Preserve clear_queue / clearing_waves updates written by oasis_clear slices.
        cur_cq = current.get("clear_queue") or {}
        my_cq = state.get("clear_queue") or {}
        merged_cq = dict(my_cq)
        for k, theirs in cur_cq.items():
            if not isinstance(theirs, dict):
                continue
            mine = merged_cq.get(k)
            if mine is None:
                # Newly queued by another slice (e.g., manager on_resume) after our snapshot.
                if float(theirs.get("queued_at") or 0) > float(state.get("_round_started_at") or 0):
                    merged_cq[k] = theirs
            elif isinstance(mine, dict):
                if float(theirs.get("attempted_at") or 0) > float(mine.get("attempted_at") or 0):
                    merged_cq[k] = theirs
        out["clear_queue"] = merged_cq
        out.pop("_round_started_at", None)

        cur_cw = current.get("clearing_waves") or {}
        my_cw = state.get("clearing_waves") or {}
        merged_cw = dict(my_cw)
        for k, theirs in cur_cw.items():
            if not isinstance(theirs, dict):
                continue
            mine = merged_cw.get(k)
            if mine is None or float(theirs.get("sent_at") or 0) > float((mine if isinstance(mine, dict) else {}).get("sent_at") or 0):
                merged_cw[k] = theirs
        out["clearing_waves"] = merged_cw

        out.pop("start_all_holds", None)
        if "start_all_refused" in current:
            out["start_all_refused"] = current["start_all_refused"]
        auto["rules"] = out

    update(mutate)


def _world_speed() -> float:
    match = re.search(r"\.x(\d+)\.", SERVER)
    return float(match.group(1)) if match else 1.0


def read_ownership_notice(page) -> str:
    """Text of the notice listing targets switched off after an ownership change."""
    try:
        return page.evaluate(
            """() => {
                const pattern = /所有權變更|所有权变更|ownership/i;
                let best = null;
                for (const node of document.querySelectorAll("div, p, span, li, td")) {
                    const text = node.innerText || "";
                    if (!pattern.test(text) || text.length > 3000) continue;
                    if (best === null || text.length < (best.innerText || "").length) best = node;
                }
                if (!best) return "";
                let box = best;
                for (let step = 0; step < 3 && box.parentElement; step += 1) {
                    if ((box.innerText || "").includes("|")) break;
                    box = box.parentElement;
                }
                return (box.innerText || "").slice(0, 3000);
            }"""
        ) or ""
    except Exception:
        return ""


_SAMPLE_LOGGED = False


def _log_sample(slots: list) -> None:
    global _SAMPLE_LOGGED
    if _SAMPLE_LOGGED or not slots:
        return
    _SAMPLE_LOGGED = True
    first = slots[0]
    print(
        f"farm sample slot_keys={first.get('keys')} target_keys={first.get('target_keys')} "
        f"type={first.get('target_type')!r} note={first.get('disabled_note')!r}",
        flush=True,
    )


def _describe(farm_list: dict, slot: dict, color: str | None = None) -> str:
    target = (slot.get("target_name") or "").strip() or "綠洲/無名目標"
    parts = [
        f"{farm_list.get('village') or '?'}",
        f"{farm_list.get('name') or '?'}",
        f"{target} ({slot.get('x')}|{slot.get('y')})",
    ]
    if color:
        parts.append(COLOR_LABEL.get(color, color))
    parts.append(position_link(SERVER, slot.get("x"), slot.get("y")))
    return "｜".join(parts)


CLEAR_SKIP_TEXT = {
    "tribe_off": "這個種族不清兵",
    "missing_slowest": "家裡沒有彩虹最慢的騎兵",
    "short_clear": "清兵兵力不足",
    "reserve": "派完後清兵騎兵少於彩虹其他騎兵的最少量",
    "demand_reserve": "派完後低於農田波次保留量",
    "steady_cap": "派完後低於穩態兵力上限",
    "follow_short": "派完後不夠發該列接著的那一波",
    "patrol_off": "清兵開關是關的",
}


REOPEN_BATCH_SIZE = 5
CLEAR_JOB_SECONDS = 180.0
TRIM_JOB_SECONDS = 300.0
TRIM_INITIAL_SECONDS = 30.0
_rule_batches: dict = {}


def _scheduler_stamp(ts: float | None = None) -> str:
    from travian.browser_scheduler import stamp
    return stamp(ts)


def _execution_id():
    try:
        import greenlet
        return id(greenlet.getcurrent())
    except ImportError:
        import threading
        return threading.get_ident()


def _save_rules(state: dict, *, force: bool = False) -> None:
    batch = _rule_batches.get(_execution_id())
    if not force and batch is not None and batch["state"] is state:
        batch["dirty"] = True
        return
    _save_rules_now(state)
    if batch is not None and batch["state"] is state:
        batch["dirty"] = False


@contextmanager
def _batch_rules(state: dict):
    eid = _execution_id()
    existing = _rule_batches.get(eid)
    if existing is not None and existing["state"] is state:
        yield existing
        return
    batch = {"state": state, "dirty": False}
    _rule_batches[eid] = batch
    try:
        yield batch
    finally:
        if existing is None:
            _rule_batches.pop(eid, None)
        else:
            _rule_batches[eid] = existing
        if batch["dirty"]:
            _save_rules_now(state)


def _active_elapsed(started: float, paused_before: float) -> float:
    from travian import browser_scheduler
    ctx = browser_scheduler.current_context()
    paused = (getattr(ctx, "paused_total", 0.0) - paused_before) if ctx is not None else 0.0
    return max(0.0, time.monotonic() - started - paused)


def _paused_total() -> float:
    from travian import browser_scheduler
    return float(getattr(browser_scheduler.current_context(), "paused_total", 0.0) or 0.0)


def start_due_farm_lists(
    page,
    *,
    last_sent: dict | None = None,
    next_due: dict | None = None,
    patrol: dict | None = None,
    rules: dict | None = None,
    now: float | None = None,
    startup: bool = False,
    lane: SendLane | None = None,
    separate_jobs: bool = False,
    job: str | None = None,
) -> dict:
    """One check round: reload the lists and apply the oasis and non-oasis rules.

    Routine sends belong to the send lane (farm_send). This round reads swords,
    sends clearing waves, switches rows on and off and runs the troop plan. With
    startup=True every village's plan runs now and only closes rows, and the send
    lane starts when this round is done.
    """
    try:
        from travian.store import load as _store_load
        _cfg = _store_load()
        if isinstance(_cfg, dict) and isinstance(_cfg.get("params"), dict) and "farm" in _cfg["params"]:
            from travian.modules.farm_rules import apply_runtime_overrides
            from travian.modules.runtime_config import runtime_farm_overrides
            apply_runtime_overrides(runtime_farm_overrides(_cfg))
    except Exception:
        pass
    lane = LANE if lane is None else lane
    live_clock = now is None
    now = time.time() if live_clock else now
    state = normalize_rules(rules)
    # Snapshot time of this round's state. The save merge re-adds another writer's clear_queue
    # entries only when they were queued after this snapshot; without it every entry this round
    # popped (cleared, pruned, returned to the manager) was written back on save.
    state["_round_started_at"] = time.time()
    prune_rules(state, now)
    refused_handled.clear()
    alerts = Alerts(state, now)
    held: set[str] = set()
    round_started = time.time()
    active_started = time.monotonic()
    paused_before = _paused_total()
    label = job or "check"
    print(f"[{_scheduler_stamp(round_started)}] farm round start job={label} startup={startup}", flush=True)
    # The farm round (check, clear and trim jobs) is the village farm-list manager's run, so
    # every write it makes (sword closes, clearing follow-ups, admission, disposition, the
    # village plan) carries the manager role. Before this, only a few inner blocks set the
    # role, and every other write in the round was refused with role=- (sword rows stayed
    # active, scouted targets were never added). The send lane presses Start all on its own
    # and the dead-farm finder runs as "finder" in its own task.
    from travian.modules.farm_manager import role as _manager_role
    try:
        with _manager_role("manager"):
            result = _farm_round(page, state, alerts, last_sent, patrol, now, startup, lane, held,
                                 live_clock=live_clock, separate_jobs=separate_jobs, job=job)
        round_finished = time.time()
        print(
            f"[{_scheduler_stamp(round_finished)}] farm round finish job={label} "
            f"start={_scheduler_stamp(round_started)} wall={round_finished-round_started:.1f}s "
            f"active={_active_elapsed(active_started, paused_before):.1f}s "
            f"opened={result.get('opened', 0)} cleared={result.get('cleared', 0)} "
            f"clear_queued={len(state.get('clear_queue') or {})} trim_queued={len(state.get('trim_queue') or {})}",
            flush=True,
        )
        result["alert_text"] = alerts.render()
        _save_rules(state)
    except Exception:
        alerts.stash()
        _save_rules(state)
        raise
    finally:
        # Saved first, so the send lane never sees a reopened row without its clock.
        lane.unblock(held)
    if startup:
        lane.init_done.set()
    return result



def oasis_rows_with_unavailable_units(oasis_rows: list, owned: dict) -> list[tuple[dict, dict]]:
    """Off oasis rows whose troops use a unit the village owns fewer of than the row needs.

    Such a row can never fit the troop plan, so it stays off forever (live 00-1C: rows of
    t1=3 / t3=2 while the village owns no t1 and one t3). Returns (slot, new_troops) where
    new_troops moves the row onto the unit other oasis rows of this village use most and the
    village owns enough of. Rows already using available units are not returned.
    """
    owned = {str(k): int(v or 0) for k, v in (owned or {}).items()}
    usage: dict[str, int] = {}
    for sl in oasis_rows:
        for u, v in (sl.get("troops") or {}).items():
            if int(v or 0) > 0 and str(u) not in ("t7", "t8", "t9", "t10"):
                usage[str(u)] = usage.get(str(u), 0) + 1
    out = []
    for sl in oasis_rows:
        if sl.get("active"):
            continue
        troops = {str(u): int(v or 0) for u, v in (sl.get("troops") or {}).items() if int(v or 0) > 0}
        if not troops:
            continue
        if all(owned.get(u, 0) >= v for u, v in troops.items()):
            continue
        need = sum(troops.values())
        own_ok = [u for u in troops if owned.get(u, 0) >= need]
        cands = [u for u, n in usage.items() if owned.get(u, 0) >= need and u not in troops]
        if not cands:
            cands = [u for u in ("t6", "t5", "t3", "t2", "t1") if owned.get(u, 0) >= need and u not in troops]
        if not cands:
            continue
        pick = max(cands, key=lambda u: (usage.get(u, 0), owned.get(u, 0), u))
        out.append((sl, {pick: need}))
    return out


def _rewrite_unavailable_oasis_units(page, village_key, oasis_rows, owned) -> int:
    todo = oasis_rows_with_unavailable_units(oasis_rows, owned)
    if not todo:
        return 0
    from travian.modules.manual_farm_optimizer import _edit_manual_slot_troops_ui

    changed = 0
    for sl, new_troops in todo[:6]:
        unit = next(iter(new_troops))
        try:
            ok, why = _edit_manual_slot_troops_ui(
                page, int(sl["list_id"]), sl["slot_id"], unit=unit, troops=int(new_troops[unit]), troops_map=dict(new_troops)
            )
        except Exception as exc:
            ok, why = False, type(exc).__name__
        print(
            f"farm oasis unit rewrite village={village_key} {sl.get('x')}|{sl.get('y')} "
            f"{sl.get('troops')} -> {new_troops} ok={ok}{'' if ok else ' why=' + str(why)}",
            flush=True,
        )
        if ok:
            sl["troops"] = dict(new_troops)
            changed += 1
    if changed:
        open_farm_lists(page, fresh=True)
    return changed



def _farm_round(page, state, alerts, last_sent, patrol, now, startup, lane, held, *, live_clock: bool = False,
                separate_jobs: bool = False, job: str | None = None) -> dict:
    last_sent = {str(key): float(value) for key, value in (last_sent or {}).items()}

    def hold(keys) -> None:
        keys = set(keys)
        held.update(keys)
        lane.block(keys)

    def cover_sends() -> None:
        """When the send lane is down, send the due rows from this page first."""
        if lane.healthy():
            return
        try:
            send_round(page, lane, notify=lambda text: alerts.state["pending_alerts"].append(text))
        except Exception as error:
            alerts.every("skipped", "cover", f"送單那邊停了，這邊代送也失敗（{type(error).__name__}）")

    cover_sends()
    # The lists and last-raid icons live in the page's viewData script. Reload so they are current.
    open_farm_lists(page, fresh=True)
    try:
        page.screenshot(path="/tmp/farm-round.png", full_page=False)
    except Exception:
        pass
    lists = list_farm_lists(page)
    page_order = [str(item["id"]) for item in lists]
    info = {str(item["id"]): item for item in lists}
    patrol_state = normalize_patrol(patrol)
    player = read_player(page)
    remember_villages(patrol_state, player)
    slots = red_sword_slots(page)
    if job == "clear":
        queued_lids = {
            str((v or {}).get("list_id") or str(k).split(":", 1)[0])
            for k, v in (state.get("clear_queue") or {}).items()
        }
        fill_lists = [fl for fl in lists if str(fl.get("id")) in queued_lids]
        slots = fill_missing_rows(page, fill_lists, slots)
    else:
        slots = fill_missing_rows(page, lists, slots)
    _log_sample(slots)
    world_speed = _world_speed()

    by_list: dict[str, list] = {}
    for slot in slots:
        by_list.setdefault(str(slot.get("list_id")), []).append(slot)
    for rows in by_list.values():
        rows.sort(key=lambda slot: (slot.get("order") is None, slot.get("order") or 0))

    # Non-oasis rows closed for a sword and now on again were reopened by hand.
    # (The loop below drops active rows from "closed", so this must run first.)
    _non_oasis_slots = [
        s for s in slots
        if not is_oasis_list(info.get(str(s.get("list_id"))) or {}, by_list.get(str(s.get("list_id"))))
    ]
    for key in note_manual_reopens(_non_oasis_slots, state, now):
        print(f"farm manual reopen {key}", flush=True)

    # Ownership changes: never touched, reported once.
    entries = parse_ownership_notice(read_ownership_notice(page))
    for slot in slots:
        key = row_key(slot)
        if slot.get("active"):
            state["ownership"].pop(key, None)
            state["closed"].pop(key, None)
            continue
        hit = ownership_match(slot, entries)
        if hit and key not in state["ownership"]:
            state["ownership"][key] = {"at": now, "label": str(hit.get("label") or "")[:80]}
        if key in state["ownership"]:
            farm_list = info.get(str(slot.get("list_id"))) or {}
            alerts.once("ownership", key, _describe(farm_list, slot))

    kinds: dict[str, str] = {}
    counts: dict[str, int] = {}
    for list_id, rows in by_list.items():
        fl_meta = info.get(list_id) or {}
        if is_holding_list_name(fl_meta.get("name")):
            kind, why = "holding", "purpose"
        elif is_oasis_list(fl_meta, rows):
            _rk, _rw = classify_list(rows)
            kind, why = "oasis", (_rw if _rk == "oasis" else "list-name")
        else:
            kind, why = classify_list(rows)
        kinds[list_id] = kind
        counts[f"{kind}:{why}"] = counts.get(f"{kind}:{why}", 0) + 1
    print(f"farm kinds {counts} ownership={len(state['ownership'])} notice={len(entries)}", flush=True)
    # Village managers run on the oasis-clear job, which finishes in about two
    # minutes. The check round is sliced for hours and its end is often never
    # reached, so the manager cannot wait there. Check-round tests call this
    # function without a job, and they keep the older sword rules.
    from travian import browser_scheduler as _mgr_bs
    _ran_managers = False
    if (job == "check" or not job) and _mgr_bs.current_context() is not None:
        try:
            from travian.modules.farm_manager import run_managers
            run_managers(page, lists, slots, kinds, state)
            _ran_managers = True
        except Exception as error:
            print(f"farm manager failed: {type(error).__name__}: {error}", flush=True)

    from travian import browser_scheduler as _bs
    _slice = _bs.current_context()
    if _slice is not None:
        def _save_slice():
            _save_rules(state, force=True)
            _save_patrol(patrol_state)
        def _resume_slice():
            open_farm_lists(page, fresh=True)
            from travian.modules import target_admission as _ta
            _ta.invalidate()
            try:
                from travian.modules.farm_manager import close_active_holding_rows
                close_active_holding_rows(page)
            except Exception as error:
                print(f"farm manager holding resume failed: {type(error).__name__}: {error}", flush=True)
        _slice.save_callback = _save_slice
        _slice.resume_callback = _resume_slice

    job_skip_admission = bool(job)
    admission_changed = False
    stats_admission_closed = 0
    if not job_skip_admission:
        # Central admission policy: re-evaluate every existing row, including active ones, before planning.
        admission_changed = False
        try:
            from travian.modules import target_admission
            from travian.modules.farm_manager import role as _manager_role
            with _manager_role("manager"):
                admission_result = target_admission.enforce(page, lists, slots, kinds, state)
            by_list = {}
            for slot in slots:
                by_list.setdefault(str(slot.get("list_id")), []).append(slot)
            for rows in by_list.values():
                rows.sort(key=lambda slot: (slot.get("order") is None, slot.get("order") or 0))
            adm_changed = bool(admission_result["deleted"] or admission_result["deactivated"] or admission_result["moved"])
            admission_changed = adm_changed
        except Exception as error:
            print(f"farm admission failed: {type(error).__name__}: {error}", flush=True)
            admission_result = {}
        if admission_changed:
            stats_admission_closed = len(admission_result.get("deactivated") or [])
            _save_rules(state)
        else:
            stats_admission_closed = 0

    # Single unified troop snapshot per round: /village/statistics/troops (total)
    # + rally-point filter=3 (own troops at home).
    from travian.modules.troop_snapshot import fetch_troop_snapshot
    from travian.modules import troop_ledger
    _snapshot_disabled = disabled_farm_list_ids(lists)
    _snapshot_villages = sorted({
        int(fl["village_id"]) for fl in lists
        if fl.get("village_id") is not None and str(fl["id"]) not in _snapshot_disabled
        and by_list.get(str(fl["id"]))
    })
    troop_snap = troop_ledger.load_snapshot(max_age=30 * 60) if job else None
    if troop_snap is None:
        troop_snap = fetch_troop_snapshot(page, rally_villages=_snapshot_villages)
        troop_ledger.save_snapshot(troop_snap)
        troop_ledger.remember_sources(lists)
    if troop_snap.total:
        for _svid, _stot in troop_snap.total.items():
            if _stot:
                state.setdefault("plan_total", {})[str(_svid)] = dict(_stot)


    from travian.modules import oasis_cache as _oasis_cache
    from travian.modules import oasis_combat as _oasis_combat
    oasis_cache = _oasis_cache.OasisCache(
        page, slots, state, read_oasis_animals,
        enabled=(read_oasis_animals is _oasis_combat.read_oasis_animals
                 and _oasis_cache.OasisCache._supports_batch(page)),
    )
    clear_started = time.monotonic()
    clear_paused = _paused_total()
    clear_attempted = [0]

    def clear_budget_exhausted() -> bool:
        if not job or not clear_attempted[0]:
            return False
        return _active_elapsed(clear_started, clear_paused) >= CLEAR_JOB_SECONDS

    plans: dict[str, dict | None] = {}
    planning_context: dict = {}
    conversion_seconds = [0.0]
    pending_need: dict[str, dict] = {}
    pending_clear: dict[str, dict] = {}
    clear_legs: dict[str, tuple[float, float | None]] = {}
    reused_clear: set[str] = set()
    followed_this_round: set[str] = set()
    unrecorded_clear_attempts = state.setdefault("clear_unconfirmed", {})
    skipped = []
    closed_now: set[str] = set()
    stats = {"closed": stats_admission_closed, "cleared": 0, "opened": 0, "single": 0}

    def tribe_of(village_key: str):
        known = (patrol_state.get("villages") or {}).get(village_key) or {}
        return known.get("tribe") if known.get("tribe") in UNITS else None

    def village_name(village_key: str) -> str:
        known = (patrol_state.get("villages") or {}).get(village_key) or {}
        return known.get("name") or village_key

    def probe_speed(village_id, tribe, home: dict, rows: list) -> float | None:
        """Read a real travel time on the send-confirm page (nothing is sent)."""
        units = [CLEAR_UNIT[tribe]] if tribe in CLEAR_UNIT else []
        units += [unit for unit in CAVALRY.get(tribe, ()) if unit not in units]
        units = [unit for unit in units if int(home.get(unit) or 0) >= 1]
        target = next(
            (slot for slot in rows if 0 < float(slot.get("distance") or 0) <= TOURNAMENT_FREE_FIELDS),
            None,
        )
        if not units or target is None:
            return None
        unit = units[0]
        lane.yield_to_send()
        result = send_clear_wave(
            page,
            village_id=village_id,
            x=int(target["x"]),
            y=int(target["y"]),
            decide=lambda form_tribe, form_home: {"units": {unit: 1}},
            dry_run=True,
        )
        if not result.get("ok"):
            return None
        measured = measured_speed_factor(target.get("distance"), tribe, {unit: 1}, world_speed, result.get("duration"))
        print(
            f"farm speed probe village={village_id} unit={unit} distance={target.get('distance')} "
            f"duration={result.get('duration')} factor={measured}",
            flush=True,
        )
        return measured

    def speed_for(village_id, village_key: str, tribe, home: dict, rows: list) -> tuple[float, int, bool]:
        """Artefact factor and Tournament Square level. Anything unread counts as no speed-up."""
        saved = (state.get("speed") or {}).get(village_key) or {}
        navigated = False
        if now - float(saved.get("ts_at") or 0) > TOURNAMENT_LEVEL_MAX_AGE_SECONDS:
            navigated = True
            try:
                level = max([item["level"] for item in list_buildings(page) if item.get("gid") == 14] or [0])
                remember_speed(state, village_key, now, ts_level=level)
            except Exception as error:
                print(f"farm tournament square unread village={village_key}: {type(error).__name__}", flush=True)
        if now - float(saved.get("factor_at") or 0) > SPEED_MAX_AGE_SECONDS:
            navigated = True
            try:
                measured = probe_speed(village_id, tribe, home, rows)
            except Exception as error:
                measured = None
                print(f"farm speed probe failed village={village_key}: {type(error).__name__}", flush=True)
            if measured is not None:
                remember_speed(state, village_key, now, factor=measured)
        factor, level = speed_inputs(state, village_key, now)
        return factor, level, navigated

    def smithy_for(village_id, village_key: str, tribe) -> tuple[dict[str, int], bool]:
        """Cached per-unit Smithy upgrade levels (6-hour TTL). Returns (levels, navigated)."""
        saved = (state.get("smithy") or {}).get(village_key) or {}
        navigated = False
        if now - float(saved.get("at") or 0) > SMITHY_LEVEL_MAX_AGE_SECONDS:
            navigated = True
            try:
                lane.yield_to_send()
                res = read_smithy_levels(page, village_id, tribe=tribe)
                levels = dict((res or {}).get("levels") or {})
                status = str((res or {}).get("status") or "missing")
                remember_smithy(state, village_key, now, levels=levels, status=status)
                print(f"farm smithy village={village_key} status={status} levels={levels}", flush=True)
            except Exception as error:
                remember_smithy(state, village_key, now, levels={}, status="error")
                print(f"farm smithy unread village={village_key}: {type(error).__name__}", flush=True)
        return smithy_inputs(state, village_key, now), navigated

    def village_plan(village_id, village_key: str) -> dict | None:
        if village_key in plans:
            return plans[village_key]
        _bs.checkpoint(f"farm_list:plan:{village_key}")
        plans[village_key] = None
        rows = []
        all_oasis_rows = []
        for list_id in page_order:
            farm_list = info.get(list_id) or {}
            if kinds.get(list_id) != "oasis":
                continue
            if str(farm_list.get("village_id") or "") != village_key:
                continue
            list_slots = sorted(
                by_list.get(list_id, []),
                key=lambda s: (
                    s.get("distance") is None,
                    float(s.get("distance") or 0.0),
                    s.get("order") is None,
                    s.get("order") or 0,
                ),
            )
            for slot in list_slots:
                all_oasis_rows.append(slot)
                if oasis_row_action(slot, state, now) in {"ok", "clear", "grace", "candidate"}:
                    rows.append(slot)
        # Closest oasis first across lists. List order put farther oasis-2 ahead of
        # oasis-1 on 08, so oasis-1 stayed fully closed while oasis-2 kept farther rows.
        rows.sort(
            key=lambda s: (
                s.get("distance") is None,
                float(s.get("distance") or 0.0),
                int(s.get("list_id") or 0),
                s.get("order") is None,
                s.get("order") or 0,
            )
        )
        if not rows:
            return None
        # Oasis rows the game refused for lack of troops: plan again now, not at the next 20-minute plan.
        marks_now = state.get("refused_rows") or {}
        village_lists = {str(slot["list_id"]) for slot in rows}
        # A refusal whose rows all went out again afterwards was a passing shortage (troops still on
        # their way home, staggered batches): it must not close oasis rows from the tail later.
        sends = state.get("row_sends") or {}

        def _last_send(slot) -> float:
            key = row_key(slot)
            stamps = sends.get(key) or []
            last = float(stamps[-1]) if stamps else 0.0
            return max(last, float((state.get("row_sent") or {}).get(key) or 0))

        recovered = []
        for lid in sorted(village_lists):
            mark = marks_now.get(f"list:{lid}")
            if not isinstance(mark, dict) or not mark.get("at"):
                continue
            open_here = [slot for slot in rows if str(slot["list_id"]) == lid and slot.get("active")]
            if open_here and all(_last_send(slot) >= float(mark["at"]) for slot in open_here):
                recovered.append(lid)
        if recovered:
            for lid in recovered:
                marks_now.pop(f"list:{lid}", None)
            print(f"farm refusal recovered village={village_key} lists={','.join(recovered)}", flush=True)
        list_marks = [marks_now[f"list:{lid}"] for lid in sorted(village_lists) if f"list:{lid}" in marks_now]
        refused_here = any(row_key(slot) in marks_now for slot in rows) or bool(list_marks)
        since_plan = now - float(state["planned_at"].get(village_key) or 0)
        cooling = float((state.get("reopen_after") or {}).get(village_key) or 0) > now
        # Not cooling, and closable oasis rows are still waiting to reopen: look again every 5 minutes.
        retry_soon = (
            not cooling
            and bool((state.get("open_pending") or {}).get(village_key))
            and since_plan >= REOPEN_RETRY_SECONDS
        )
        if not startup and not refused_here and since_plan < PLAN_INTERVAL_SECONDS and not retry_soon:
            return None
        def _read_home_and_clocks():
            for _attempt in range(2):
                lane.yield_to_send()
                seq_before = getattr(lane, "send_seq", None)
                _learned = learn_village(page, village_id)
                _home = _home_troops(page) if _learned.get("player") else {}
                _plan_now = time.time() if live_clock else now
                _refresh_clocks_from_store(state)
                if (
                    _attempt == 0
                    and seq_before is not None
                    and (getattr(lane, "busy", False) or getattr(lane, "send_seq", seq_before) != seq_before)
                ):
                    continue
                return _learned, _home, _plan_now
            return _learned, _home, _plan_now

        snap_total = troop_snap.total_for(village_id)
        snap_home = troop_snap.home_for(village_id)
        snap_tribe = troop_snap.tribe_for(village_id)
        if not snap_total:
            print(
                f"farm plan skipped village={village_key} reason=troop_snapshot_missing",
                flush=True,
            )
            return None
        tribe = snap_tribe if snap_tribe in UNITS else tribe_of(village_key)
        if tribe is None:
            learned, _home_unused, _plan_now_unused = _read_home_and_clocks()
            if learned.get("player"):
                remember_villages(patrol_state, learned["player"])
            tribe = learned.get("tribe") if learned.get("tribe") in UNITS else tribe_of(village_key)
            open_farm_lists(page, fresh=True)
            if tribe is None:
                alerts.every("plan_unread", village_key, f"{village_name(village_key)}：讀不到種族")
                return None
        home = snap_home
        plan_now = time.time() if live_clock else now
        _refresh_clocks_from_store(state)
        if not startup:
            state["planned_at"][village_key] = plan_now
        factor, level, speed_navigated = speed_for(village_id, village_key, tribe, home or snap_total, rows)
        if speed_navigated:
            open_farm_lists(page, fresh=True)
        owned_now = dict(snap_total)
        if _rewrite_unavailable_oasis_units(page, village_key, all_oasis_rows, owned_now):
            lane.yield_to_send()
            _refresh_clocks_from_store(state)
            plan_now = time.time() if live_clock else now
        led = ledgers.get(int(village_id))
        non_oasis_res = None
        if led is not None and led.total:
            non_oasis_res = {
                u: max(0, int(n) - int(led.oasis_budget.get(u, 0)))
                for u, n in snap_total.items()
            }
        plan = plan_village(
            rows,
            tribe,
            home,
            world_speed=world_speed,
            artifact=factor,
            ts_level=level,
            open_limit=None,
            state=state,
            now=plan_now,
            total_owned=snap_total,
            non_oasis_reserved=non_oasis_res,
            require_total_owned=True,
        )
        if plan.get("unread"):
            alerts.every("plan_unread", village_key, f"{village_name(village_key)}：有列讀不到兵數或距離，暫不規劃")
            return None
        state.setdefault("plan_total", {})[village_key] = dict(plan.get("total") or {})
        state.setdefault("open_pending", {})[village_key] = len(plan.get("open") or [])
        if plan.get("close"):
            # Troops were short: no reopening for 20 minutes.
            state.setdefault("reopen_after", {})[village_key] = max(
                float((state.get("reopen_after") or {}).get(village_key) or 0), plan_now + PLAN_INTERVAL_SECONDS
            )
        elif snap_total and plan.get("open"):
            # Unified statistics total confirms troops fit: clear any stale shortage cooldown.
            (state.get("reopen_after") or {}).pop(village_key, None)
        last = plan.get("last") or {}
        print(
            f"farm plan village={village_key} startup={startup} rows={len(rows)} keep={len(plan['keep'])} "
            f"close={len(plan['close'])} open={len(plan['open'])} speed={factor} ts={level} last={last} "
            f"total={plan['total']} oasis_budget={plan.get('oasis_budget')}",
            flush=True,
        )
        if refused_here:
            marks = state.get("refused_rows") or {}
            for slot in rows:
                marks.pop(row_key(slot), None)
            for lid in village_lists:
                marks.pop(f"list:{lid}", None)
            print(
                f"farm plan refusal ignored village={village_key} "
                f"close_from_tail=0 reason=single_press_refusal",
                flush=True,
            )
        if float((state.get("reopen_after") or {}).get(village_key) or 0) > now:
            plan["open"] = []
        # Rows about to close leave the send lane now.
        hold(row_key(slot) for slot in plan["close"])
        plans[village_key] = plan
        if not plan.get("close") and not (
            float((state.get("reopen_after") or {}).get(village_key) or 0) > now
        ):
            planning_context[village_key] = (
                rows, tribe,
                dict(world_speed=world_speed, artifact=factor, ts_level=level, open_limit=None,
                     state=state, now=plan_now, total_owned=snap_total,
                     non_oasis_reserved=non_oasis_res, require_total_owned=True),
            )
        return plan

    def write_oasis_conversion(slot, new) -> bool:
        # All oasis composition changes go through the existing troop write gateway.
        from travian.modules import troop_gateway
        from travian.modules.manual_farm_optimizer import _edit_manual_slot_troops_ui

        lane.yield_to_send()
        unit = next(iter(new))
        before = dict(slot.get("troops") or {})
        started = time.monotonic()
        paused = _paused_total()
        try:
            with troop_gateway.write_reason("oasis_reopen_use_available_unit"):
                troop_gateway._local.replacement = None
                ok, why = _edit_manual_slot_troops_ui(
                    page, int(slot["list_id"]), slot["slot_id"],
                    unit=unit, troops=int(new[unit]), troops_map=dict(new),
                )
            replacement = troop_gateway.last_replacement(slot["list_id"], slot["slot_id"])
            if replacement is not None:
                slot["slot_id"] = replacement
        except Exception as error:
            ok, why = False, type(error).__name__
        print(
            f"farm ledger write reason=oasis_reopen_use_available_unit list={slot['list_id']} "
            f"{slot['x']}|{slot['y']} before={before} troops={new} ok={ok}"
            f"{'' if ok else ' why=' + str(why)}",
            flush=True,
        )
        if job != "clear":
            conversion_seconds[0] += _active_elapsed(started, paused)
        if ok:
            slot["troops"] = dict(new)
        return bool(ok)

    def prepare_oasis_openings(village_key: str, plan: dict | None) -> None:
        # Allocate remaining troops to verified safe oases after startup.
        # Startup planning only decides which rows must close; candidate reads wait
        # until the opening phase so the initial send lane is not delayed.
        context = planning_context.pop(village_key, None)
        if plan is None or context is None or not oasis_cache.enabled:
            return
        rows, tribe, kwargs = context
        from travian.modules.farm_rules import alternative_oasis_troops
        from travian.modules import troop_gateway

        excluded = set(state.get("follow_after") or {}) | set(followed_this_round) | set(closed_now)
        candidates = []
        for slot in rows:
            k = row_key(slot)
            if slot.get("active") or k in excluded or str(slot["list_id"]) in disabled_farm_list_ids(lists):
                continue
            if oasis_row_action(slot, state, now) != "candidate" or slot_color(slot) != "green":
                continue
            if outbound_clearing_wave(state, k, time.time() if live_clock else now) is not None:
                continue
            if k in unrecorded_clear_attempts:
                continue
            candidates.append(slot)

        inactive = [slot for slot in rows if not slot.get("active")]
        contested = len(plan.get("open") or []) < len(inactive)
        if not contested:
            return
        lane.yield_to_send()
        oasis_cache.prefetch(candidates)
        safe = set()
        needs_clearing = set()
        for slot in candidates:
            data = oasis_cache.peek(int(slot["x"]), int(slot["y"]))
            if data and data.get("status") == "ok":
                if any(int(v or 0) > 0 for v in (data.get("animals") or {}).values()):
                    needs_clearing.add(row_key(slot))
                else:
                    safe.add(row_key(slot))
        can_clear = bool(patrol_state.get("enabled")) and tribe in CLEAR_UNIT
        if not can_clear:
            needs_clearing.clear()
        if not safe and not needs_clearing:
            return

        budget = plan.get("oasis_budget") or {}
        home_now = troop_snap.home_for(int(village_key)) if str(village_key).isdigit() else {}
        alternatives = {}
        for slot in candidates:
            k = row_key(slot)
            if k not in safe and k not in needs_clearing:
                continue
            if slot.get("slot_id") is None:
                continue
            options = alternative_oasis_troops(slot, tribe, rows, budget)
            options = [
                troops for troops in options
                if all(int((home_now or {}).get(u, 0)) >= n for u, n in troops.items())
            ]
            if options:
                alternatives[k] = options

        # Rows closed earlier in this round stay closed until the next round.
        considered = [slot for slot in rows if slot.get("active") or row_key(slot) not in closed_now]
        refined = plan_village(
            considered, tribe, home_now or {}, **kwargs,
            priority_open=safe, alternative_troops=alternatives,
        )
        if refined.get("unread") or refined.get("close"):
            return

        proposed = dict(refined.get("rewrites") or {})
        # Rows needing clearing are converted by the separate clearing job, just before
        # their wave is sent, so they do not delay reopening already safe rows.
        deferred_rewrites = {k: dict(v) for k, v in proposed.items() if k in needs_clearing}
        immediate = {k: dict(v) for k, v in proposed.items() if k not in deferred_rewrites}
        failed = set()
        wrote = False
        if immediate:
            from travian.modules import target_admission

            open_farm_lists(page)
            for slot in refined["open"]:
                k = row_key(slot)
                if k not in immediate:
                    continue
                if conversion_seconds[0] >= 120.0:
                    failed.add(k)
                    continue
                fl = info.get(str(slot["list_id"])) or {}
                decision = target_admission.write_decision(
                    page, slot["x"], slot["y"], operation="open",
                    list_id=int(slot["list_id"]), list_name=str(fl.get("name") or ""),
                )
                if decision.blocked:
                    failed.add(k)
                    continue
                if write_oasis_conversion(slot, immediate[k]):
                    wrote = True
                else:
                    failed.add(k)
            if wrote:
                open_farm_lists(page, fresh=True)

        refined["deferred_rewrites"] = {
            k: {
                "before": troop_ledger.clean((next(slot for slot in rows if row_key(slot) == k)).get("troops")),
                "troops": dict(v),
            }
            for k, v in deferred_rewrites.items()
        }
        refined["open"] = [slot for slot in refined["open"] if row_key(slot) not in failed]
        refined["keep"] = [slot for slot in refined["keep"] if row_key(slot) not in failed]
        refined["rewrites"] = {k: v for k, v in immediate.items() if k not in failed}
        plans[village_key] = refined
        state.setdefault("open_pending", {})[village_key] = len(refined["open"])

        # Older deferred clearing must not reopen rows whose capacity now belongs to
        # verified safe rows. Waves already sent and previously active rows are retained.
        selected = {row_key(slot) for slot in refined["open"]}
        queue = state.setdefault("clear_queue", {})
        removed = 0
        for slot in rows:
            k = row_key(slot)
            q = queue.get(k)
            if not isinstance(q, dict) or slot.get("active") or k in selected:
                continue
            if q.get("was_active") or k in (state.get("follow_after") or {}):
                continue
            if outbound_clearing_wave(state, k, time.time() if live_clock else now) is not None:
                continue
            queue.pop(k, None)
            removed += 1
        print(
            f"farm plan safe allocation village={village_key} safe={len(safe)} "
            f"open={len(refined['open'])} rewritten={len(refined['rewrites'])} "
            f"failed={len(failed)} stale_clear_removed={removed} used={refined.get('used')}",
            flush=True,
        )
        _save_rules(state)

    def close_row(farm_list, slot, reason: str, kind: str | None, color: str | None = None) -> bool:
        key = row_key(slot)
        hold([key])
        lane.yield_to_send()
        open_farm_lists(page)
        outcome = deactivate_slot(page, int(slot["list_id"]), slot["slot_id"]) if slot.get("slot_id") is not None else ""
        first_fail = LAST_CLOSE_FAIL if not outcome else ""
        if not outcome and slot.get("slot_id") is not None:
            # One more try on a freshly loaded page: a menu click can miss while the lists redraw.
            lane.yield_to_send()
            open_farm_lists(page, fresh=True)
            outcome = deactivate_slot(page, int(slot["list_id"]), slot["slot_id"])
            if outcome:
                print(f"farm close retry ok {farm_list.get('name')} {slot.get('x')}|{slot.get('y')}", flush=True)
        text = _describe(farm_list, slot, color)
        detail = "" if outcome else f" why={first_fail or '-'}/{LAST_CLOSE_FAIL or '-'}"
        print(f"farm close {reason} {farm_list.get('name')} {slot.get('x')}|{slot.get('y')} -> {outcome or 'failed'}{detail}", flush=True)
        if not outcome:
            alerts.every("close_failed", key, f"關不掉：{text}")
            if reason == "plan":
                # Troops are short for this row: keep it out of the send lane and try again next round.
                state.setdefault("close_retry", {})[key] = now
            return False
        state.get("close_retry", {}).pop(key, None)
        closed_now.add(key)
        stats["closed"] += 1
        state["closed"][key] = {"reason": reason, "at": now}
        if reason == "sword":
            state["closed"][key]["color"] = color or slot_color(slot)
            state["closed"][key]["raid_at"] = slot.get("raid_at")
            # A new sword close ends an earlier manual reopen.
            state.setdefault("allow_yellow", {}).pop(key, None)
            state.setdefault("reopened_red", {}).pop(key, None)
        state["grace"].pop(key, None)
        if kind:
            note = "（本來就關著）" if outcome == "already" else ""
            if not sword_event_seen(state, kind, key, slot.get("raid_at")):
                alerts.once(kind, f"{key}:{slot.get('raid_at') or ''}", text + note)
                sword_event_mark(state, kind, key, slot.get("raid_at"), now)
        return True

    # Rows whose follow-up waits for the clearing wave stay out of the send lane.
    hold(state["follow_after"].keys())

    disabled_lists: set[str] = disabled_farm_list_ids(lists)

    def enforce_disabled_villages(disabled: set[str]) -> None:
        from travian.modules.farm_manager import role as _manager_role
        with _manager_role("manager"):
            return _enforce_disabled_villages_impl(disabled)

    def _enforce_disabled_villages_impl(disabled: set[str]) -> None:
        """Switch off active rows of disabled villages and forget their pending follow/grace state."""
        changed = False
        for bucket in ("follow_after", "grace", "clear_meta"):
            store = state.get(bucket)
            if not isinstance(store, dict):
                continue
            for key in [k for k in store if str(k).split(":", 1)[0] in disabled]:
                store.pop(key, None)
                changed = True
                print(f"farm disabled village drop {bucket} {key}", flush=True)
        waves = state.get("clearing_waves")
        if isinstance(waves, dict):
            for wk, wave in list(waves.items()):
                if str((wave or {}).get("row_key") or "").split(":", 1)[0] in disabled:
                    waves.pop(wk, None)
                    changed = True
        for slot in slots:
            lid = str(slot.get("list_id"))
            if lid not in disabled or not slot.get("active") or slot.get("slot_id") is None:
                continue
            key = row_key(slot)
            hold([key])
            lane.yield_to_send()
            outcome = deactivate_slot(page, int(lid), slot["slot_id"])
            farm_list = info.get(lid) or {}
            print(
                f"farm disabled village close {farm_list.get('village') or farm_list.get('village_id')} "
                f"{farm_list.get('name')} {slot.get('x')}|{slot.get('y')} -> {outcome or 'failed'}",
                flush=True,
            )
            if outcome:
                slot["active"] = False
                stats["closed"] += 1
                state.setdefault("closed", {})[key] = {"reason": "village_disabled", "at": now}
                changed = True
            else:
                alerts.every("close_failed", key, f"關不掉：{_describe(farm_list, slot)}（村莊已停用）")
        if changed:
            _save_rules(state)

    def _send_due_follows_once() -> None:
        current = {row_key(slot): slot for slot in slots}
        follow_left_page = False
        follow_items = list(state["follow_after"].items())
        for follow_index, (key, item) in enumerate(follow_items):
            if follow_index % REOPEN_BATCH_SIZE == 0:
                batch_state = _rule_batches.get(_execution_id())
                if follow_index and batch_state and batch_state["dirty"]:
                    _save_rules(state, force=True)
                due_slots = []
                for fk, fi in follow_items[follow_index:follow_index + REOPEN_BATCH_SIZE]:
                    fs = current.get(fk)
                    if fs is None or str(fk).split(":", 1)[0] in disabled_lists:
                        continue
                    if not fs.get("active") and not fi.get("reactivate"):
                        continue
                    ft = time.time()
                    fw = outbound_clearing_wave(state, fk, ft)
                    if ft < float(fi.get("not_before") or 0):
                        continue
                    if fw is not None and ft < float(fw["lands_at"]) + FOLLOW_MARGIN_SECONDS:
                        continue
                    due_slots.append(fs)
                if due_slots:
                    oasis_cache.prefetch(due_slots)
            if str(key).split(":", 1)[0] in disabled_lists:
                state["follow_after"].pop(key, None)
                continue
            slot = current.get(key)
            if slot is None:
                state["follow_after"].pop(key, None)
                continue
            reactivate = bool(item.get("reactivate"))
            if not slot.get("active"):
                closed_reason = str((state.get("closed") or {}).get(key, {}).get("reason") or "")
                if not reactivate or (closed_reason and closed_reason != "clearing_wait"):
                    state["follow_after"].pop(key, None)
                    continue
            farm_list = info.get(str(slot.get("list_id"))) or {"id": slot.get("list_id")}
            village_key = str(farm_list.get("village_id") or "")
            now_follow = time.time()
            # Never release a follow-up while this row still has an unlanded clearing wave
            # (also neutralizes stale premature not_before values persisted by older code).
            wave = outbound_clearing_wave(state, key, now_follow)
            if wave is not None and now_follow < float(wave["lands_at"]) + FOLLOW_MARGIN_SECONDS:
                floor_nb = float(wave["lands_at"]) + FOLLOW_MARGIN_SECONDS
                if float(item.get("not_before") or 0) < floor_nb:
                    item["not_before"] = floor_nb
                    _save_rules(state)
                    print(
                        f"farm follow extended {farm_list.get('name')} {slot['x']}|{slot['y']} "
                        f"until={int(floor_nb - now_follow)}s",
                        flush=True,
                    )
                continue
            # follow_after is only recorded when the follow-up is faster than the clearing wave
            # (by actual speeds, any tribe: Teuton Clubswingers, Egyptian Anhur Guards after
            # Resheph Chariots, ...). Wait for not_before whatever the tribe.
            if now_follow < float(item.get("not_before") or 0):
                continue
            follow_tribe = tribe_of(village_key)
            if slot.get("x") is not None and slot.get("y") is not None and hasattr(page, "goto"):
                lane.yield_to_send()
                try:
                    before_nav = oasis_cache.stats["fallback"]
                    oasis_info = oasis_cache.read(page, int(slot["x"]), int(slot["y"])) or {}
                except Exception as error:
                    oasis_info = {"status": "unreadable", "reason": type(error).__name__, "animals": {}}
                    before_nav = -1
                if not oasis_cache.enabled or oasis_cache.stats["fallback"] != before_nav:
                    follow_left_page = True
                ostatus = oasis_info.get("status") or "unreadable"
                if ostatus == "occupied":
                    state["ownership"][key] = now_follow
                    state["follow_after"].pop(key, None)
                    state["grace"].pop(key, None)
                    alerts.once("ownership", key, f"{_describe(farm_list, slot)}（綠洲已被佔領，取消跟進）")
                    print(f"farm follow aborted occupied {farm_list.get('name')} {slot['x']}|{slot['y']}", flush=True)
                    if slot.get("active"):
                        open_farm_lists(page, fresh=True)
                        follow_left_page = False
                        close_row(farm_list, slot, "ownership", None)
                    _save_rules(state)
                    continue
                if ostatus != "ok":
                    item["not_before"] = now_follow + FOLLOW_CHECK_RETRY_SECONDS
                    _save_rules(state)
                    print(
                        f"farm follow check_retry {farm_list.get('name')} {slot['x']}|{slot['y']} "
                        f"status={ostatus} reason={oasis_info.get('reason')}",
                        flush=True,
                    )
                    continue
                animals = {k: int(v or 0) for k, v in (oasis_info.get("animals") or {}).items() if int(v or 0) > 0}
                if animals:
                    s_levels = {}
                    if follow_tribe in UNIT_STATS:
                        s_levels, s_nav = smithy_for(farm_list.get("village_id"), village_key, follow_tribe)
                        if s_nav:
                            follow_left_page = True
                    follow_troops = {
                        str(u): int(v or 0)
                        for u, v in (slot.get("troops") or {}).items()
                        if int(v or 0) > 0
                    }
                    unsafe = oasis_wave_is_unsafe(
                        follow_tribe,
                        follow_troops,
                        animals,
                        smithy_levels=s_levels,
                    )
                    if unsafe:
                        state["follow_after"].pop(key, None)
                        state["grace"].pop(key, None)
                        if slot.get("active"):
                            open_farm_lists(page, fresh=True)
                            follow_left_page = False
                            close_row(farm_list, slot, "clear_incomplete", None)
                        else:
                            state["closed"][key] = {
                                "reason": "clear_incomplete",
                                "at": now_follow,
                                "animals": animals,
                            }
                        _save_rules(state)
                        print(
                            f"farm follow aborted animals {farm_list.get('name')} {slot['x']}|{slot['y']} "
                            f"animals={animals}",
                            flush=True,
                        )
                        alerts.every(
                            "clear_blocked",
                            f"{key}:follow_animals",
                            f"{_describe(farm_list, slot)}：清兵後仍有野獸（{format_animals_zh(animals)}），取消跟進",
                        )
                        continue
            if follow_left_page:
                open_farm_lists(page, fresh=True)
                follow_left_page = False
            if not slot.get("active"):
                lane.yield_to_send()
                from travian.modules.farm_manager import role as _manager_role
                with _manager_role("manager"):
                    _react_ok = activate_slot(page, int(slot["list_id"]), slot["slot_id"])
                if not _react_ok:
                    print(f"farm follow reactivate failed {farm_list.get('name')} {slot['x']}|{slot['y']}", flush=True)
                    continue
                slot["active"] = True
                state["closed"].pop(key, None)
                record_row_opened(state, key, time.time())
                stats["opened"] += 1
            state["follow_after"].pop(key, None)
            followed_this_round.add(key)
            follow_single(farm_list, slot, follow_tribe)
            if (state["grace"].get(key) or {}).get("pending"):
                # Not sent: the routine send may take it now, the clearing wave has landed.
                pass
        if follow_left_page:
            open_farm_lists(page, fresh=True)

    def send_due_follows() -> None:
        with _batch_rules(state):
            _send_due_follows_once()

    def farm_rows(farm_list, rows) -> None:
        with _batch_rules(state):
            for index, slot in enumerate(rows):
                action = farm_row_action(slot, state)
                if action == "close":
                    close_row(farm_list, slot, "sword", "sword", slot_color(slot))
                if (index + 1) % REOPEN_BATCH_SIZE == 0:
                    batch = _rule_batches.get(_execution_id())
                    if batch and batch["dirty"]:
                        _save_rules(state, force=True)

    def follow_single(farm_list, slot, tribe) -> None:
        """Release a reopened row to the next scheduled Start all; never send it by itself."""
        key = row_key(slot)
        village_key = str(farm_list.get("village_id") or "")
        factor, level = speed_inputs(state, village_key, now)
        leg = one_way_seconds(
            slot.get("distance"), slowest_speed(tribe, slot.get("troops") or {}), world_speed, factor, level
        )
        if not (state["grace"].get(key) or {}).get("pending"):
            open_grace(state, slot, time.time(), leg)
        _save_rules(state)
        print(f"farm follow queued for start_all {farm_list.get('name')} {slot['x']}|{slot['y']}", flush=True)

    def _batched_oasis(fn):
        import functools

        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            with _batch_rules(state):
                result = fn(*args, **kwargs)
                batch = _rule_batches.get(_execution_id())
                if batch is not None and state.get("clear_queue"):
                    batch["dirty"] = True
                return result
        return wrapped

    @_batched_oasis
    def oasis_rows(farm_list, rows, *, closes_only: bool = False, phase: str = "open") -> None:
        from travian.modules.farm_manager import role as _manager_role
        with _manager_role("manager"):
            return _oasis_rows_impl(farm_list, rows, closes_only=closes_only, phase=phase)

    def _oasis_rows_impl(farm_list, rows, *, closes_only: bool = False, phase: str = "open") -> None:
        """Apply the oasis rules to one list."""
        list_id = str(farm_list["id"])
        village_id = farm_list.get("village_id")
        village_key = str(village_id or "")
        action_rows = rows if phase != "clear" else by_list.get(list_id, rows)
        actions = {row_key(slot): oasis_row_action(slot, state, now) for slot in action_rows}
        if phase != "clear":
            for slot in rows:
                gkey = row_key(slot)
                if slot.get("active") and actions[gkey] == "ok" and gkey in state["grace"]:
                    if grace_status(slot, state["grace"].get(gkey), now) != "waiting":
                        state["grace"].pop(gkey, None)
                        (state.get("clear_meta") or {}).pop(gkey, None)
            for slot in rows:
                if slot.get("active") and slot_color(slot) in ("red", "yellow"):
                    wkey = row_key(slot)
                    now_wait = time.time()
                    wait_item = (state.get("follow_after") or {}).get(wkey)
                    wave = outbound_clearing_wave(state, wkey, now_wait)
                    if wave is not None and now_wait < float(wave["lands_at"]) + FOLLOW_MARGIN_SECONDS:
                        floor_nb = float(wave["lands_at"]) + FOLLOW_MARGIN_SECONDS
                        if isinstance(wait_item, dict):
                            if float(wait_item.get("not_before") or 0) < floor_nb:
                                wait_item["not_before"] = floor_nb
                        elif actions.get(wkey) != "grace":
                            w_tribe = tribe_of(village_key)
                            w_factor, w_level = speed_inputs(state, village_key, now_wait)
                            w_follow_leg = one_way_seconds(
                                slot.get("distance"),
                                slowest_speed(w_tribe, slot.get("troops") or {}),
                                world_speed,
                                w_factor,
                                w_level,
                            )
                            if w_follow_leg is None or now_wait + float(w_follow_leg) < floor_nb:
                                wait_item = {
                                    "not_before": floor_nb,
                                    "list_id": str(slot["list_id"]),
                                    "slot_id": str(slot["slot_id"]),
                                    "reactivate": True,
                                }
                                state["follow_after"][wkey] = wait_item
                                hold([wkey])
                    if isinstance(wait_item, dict) and now_wait < float(wait_item.get("not_before") or 0):
                        # Peter 16:48: do not close an active red/yellow oasis while clearing is in transit.
                        _in_transit = False
                        _w = outbound_clearing_wave(state, wkey, now_wait)
                        if slot.get("active") and slot_color(slot) in ("red", "yellow") and _w and now_wait < float(_w.get("lands_at") or 0):
                            _in_transit = True
                            wait_item["reactivate"] = False
                        if not _in_transit and close_row(farm_list, slot, "clearing_wait", None):
                            wait_item["reactivate"] = True
                            _save_rules(state)
                            print(
                                f"farm close clearing_wait {farm_list.get('name')} {slot['x']}|{slot['y']} "
                                f"until={int(float(wait_item['not_before']) - now_wait)}s",
                                flush=True,
                            )
            for slot in rows:
                if slot.get("active") and slot_color(slot) == "yellow":
                    ykey = row_key(slot)
                    if not sword_event_seen(state, "oasis_yellow", ykey, slot.get("raid_at")):
                        alerts.once("oasis_yellow", f"{ykey}:{slot.get('raid_at') or ''}", _describe(farm_list, slot, "yellow"))
                        sword_event_mark(state, "oasis_yellow", ykey, slot.get("raid_at"), now)
            for slot in rows:
                if actions[row_key(slot)] == "close_red":
                    ckey = row_key(slot)
                    # Peter 16:48: a red/yellow oasis stays open while its clearing wave is still in transit.
                    _wave = outbound_clearing_wave(state, ckey, time.time())
                    if slot.get("active") and _wave and time.time() < float(_wave.get("lands_at") or 0):
                        lands = float(_wave["lands_at"])
                        state.setdefault("follow_after", {})[ckey] = {
                            "not_before": lands,
                            "list_id": str(slot["list_id"]),
                            "slot_id": str(slot["slot_id"]),
                            "reactivate": False,
                        }
                        print(
                            f"farm kept oasis sword open {farm_list.get('name')} {slot['x']}|{slot['y']} "
                            f"clearing_in_flight lands_in={int(lands - time.time())}s",
                            flush=True,
                        )
                        continue
                    col = slot_color(slot) if slot_color(slot) in ("red", "yellow") else "red"
                    meta = (state.get("clear_meta") or {}).pop(ckey, None)
                    if isinstance(meta, dict):
                        post_animals = None
                        if hasattr(page, "goto") and slot.get("x") is not None and slot.get("y") is not None:
                            try:
                                before_nav = oasis_cache.stats["fallback"]
                                post_info = oasis_cache.read(page, int(slot["x"]), int(slot["y"]))
                                if post_info.get("status") == "ok":
                                    post_animals = post_info.get("animals")
                                if not oasis_cache.enabled or oasis_cache.stats["fallback"] != before_nav:
                                    open_farm_lists(page, fresh=True)
                            except Exception:
                                post_animals = None
                        print(
                            f"farm close_red animals {farm_list.get('name')} {slot['x']}|{slot['y']} "
                            f"pre={meta.get('animals')} post={post_animals} travel_s={meta.get('travel_s')}",
                            flush=True,
                        )
                    close_row(farm_list, slot, "sword", "oasis_yellow" if col == "yellow" else "oasis_red", col)
            if closes_only:
                return
            # Fragile active oasis row guard (moved from send lane to check-lane planner).
            if hasattr(page, "goto"):
                f_tribe = tribe_of(village_key)
                if f_tribe is not None:
                    f_checked = state.setdefault("fragile_checked_at", {})
                    f_smithy, f_snav = smithy_for(village_id, village_key, f_tribe)
                    f_left_page = bool(f_snav)
                    f_to_close: list[tuple[dict, str, dict]] = []
                    fragile_rows = [
                        row for row in rows
                        if row.get("active") and actions.get(row_key(row)) == "ok"
                        and row_key(row) not in closed_now
                        and row.get("x") is not None and row.get("y") is not None
                        and now - float(f_checked.get(row_key(row)) or 0) >= 600.0
                        and oasis_wave_is_fragile(f_tribe, row.get("troops"), smithy_levels=f_smithy)
                    ]
                    fragile_rows.sort(key=lambda row: (troop_ledger.distance_of(row), row_key(row)))
                    fragile_index = {row_key(row): i for i, row in enumerate(fragile_rows)}
                    for slot in rows:
                        fkey = row_key(slot)
                        if not slot.get("active") or actions.get(fkey) != "ok" or fkey in closed_now:
                            continue
                        if slot.get("x") is None or slot.get("y") is None:
                            continue
                        if not oasis_wave_is_fragile(f_tribe, slot.get("troops"), smithy_levels=f_smithy):
                            continue
                        if now - float(f_checked.get(fkey) or 0) < 600.0:
                            continue
                        lane.yield_to_send()
                        fi = fragile_index.get(fkey)
                        if fi is not None and fi % REOPEN_BATCH_SIZE == 0:
                            oasis_cache.prefetch(fragile_rows[fi:fi + REOPEN_BATCH_SIZE])
                        before_nav = oasis_cache.stats["fallback"]
                        try:
                            f_info = oasis_cache.read(page, int(slot["x"]), int(slot["y"])) or {}
                        except Exception:
                            f_info = {"status": "unreadable", "animals": {}}
                            before_nav = -1
                        if not oasis_cache.enabled or oasis_cache.stats["fallback"] != before_nav:
                            f_left_page = True
                        f_status = f_info.get("status") or "unreadable"
                        if f_status == "occupied":
                            f_checked[fkey] = now
                            f_to_close.append((slot, "ownership", {}))
                        elif f_status == "ok":
                            f_checked[fkey] = now
                            f_animals = {k: int(v or 0) for k, v in (f_info.get("animals") or {}).items() if int(v or 0) > 0}
                            if f_animals:
                                f_to_close.append((slot, "animals_live", f_animals))
                    if f_left_page:
                        open_farm_lists(page, fresh=True)
                    for slot, f_reason, f_animals in f_to_close:
                        fkey = row_key(slot)
                        if f_reason == "ownership":
                            state["ownership"][fkey] = now
                            alerts.once("ownership", fkey, f"{_describe(farm_list, slot)}（巡檢發現綠洲已被佔領，已停發）")
                            close_row(farm_list, slot, "ownership", None)
                        else:
                            sig = animals_signature(f_animals)
                            alerts.once("oasis_animals", f"{fkey}:{sig}", f"{_describe(farm_list, slot)}：{format_animals_zh(f_animals)}")
                            close_row(farm_list, slot, "animals_live", None)
                            if fkey in state.get("closed", {}):
                                state["closed"][fkey]["animals"] = f_animals
            plan = village_plan(village_id, village_key) if village_id else None
            # Troops short: every row over the limit closes now. Fewer open rows is fine; too many is not.
            plan_close = {row_key(slot) for slot in (plan or {}).get("close", []) if str(slot["list_id"]) == list_id}
            # Plan closes that failed in an earlier round are tried again until they go through.
            retry_close = state.get("close_retry") or {}
            for slot in rows:
                key = row_key(slot)
                if key in retry_close:
                    if slot.get("active"):
                        plan_close.add(key)
                    else:
                        retry_close.pop(key, None)
            hold(key for key in plan_close)
            for slot in rows:
                key = row_key(slot)
                if key in plan_close and key not in closed_now:
                    if close_row(farm_list, slot, "plan", None):
                        alerts.always("plan", f"兵力不足，關掉 {farm_list.get('name')} ({slot['x']}|{slot['y']})")
        if phase == "clear":
            queue = state.setdefault("clear_queue", {})
            queued_rows = [
                slot for slot in rows
                if row_key(slot) in queue
                and (row_key(slot) not in closed_now
                     or ((state.get("closed") or {}).get(row_key(slot)) or {}).get("reason") == "clear_pending")
                and row_key(slot) not in (state.get("follow_after") or {})
            ]
            plan_open = [slot for slot in queued_rows if queue[row_key(slot)].get("planned")]
            to_clear = queued_rows
            saved_led = ledgers.get(int(village_id)) if village_id else None
            previous_plan = plans.get(village_key)
            if previous_plan:
                plan = previous_plan
            elif saved_led is not None and saved_led.total:
                plan = {"total": dict(saved_led.total), "oasis_budget": dict(saved_led.oasis_budget)}
            else:
                plan = None
        else:
            if village_id:
                prepare_oasis_openings(village_key, plan)
                plan = plans.get(village_key, plan)
            skip_follow = set(state.get("follow_after") or {}) | followed_this_round
            plan_open = [
                slot for slot in (plan or {}).get("open", [])
                if str(slot["list_id"]) == list_id
                and actions.get(row_key(slot)) == "candidate"
                and row_key(slot) not in skip_follow
            ]
            to_clear = [
                slot for slot in rows
                if actions[row_key(slot)] == "clear"
                and row_key(slot) not in closed_now
                and row_key(slot) not in skip_follow
            ]
            to_clear += plan_open
        if not to_clear:
            return
        tribe = tribe_of(village_key)
        village_rows = [
            slot
            for other_id in page_order
            if kinds.get(other_id) == "oasis" and str((info.get(other_id) or {}).get("village_id") or "") == village_key
            for slot in by_list.get(other_id, [])
            if slot.get("active")
        ]
        opened, blocked_open = [], []
        direct_reopen_keys: set[str] = set()
        left_page = False
        plan_open_ids = {row_key(item) for item in plan_open}
        farm_rows_here = [
            slot
            for other_id in page_order
            if kinds.get(other_id) == "farm" and str((info.get(other_id) or {}).get("village_id") or "") == village_key
            for slot in by_list.get(other_id, [])
            if slot.get("active")
        ]
        speed_factor, speed_level = speed_inputs(state, village_key, now)
        clearing_out: dict[str, int] = pending_clear.setdefault(village_key, {})
        # A pending row whose clearing wave cannot go now (many animals, reserve) does not hold back
        # the pending rows behind it: a later row may need a much smaller wave. Later pending rows are
        # skipped only when home cannot hold the smallest clearing wave (floor) any more.
        reopen_floor_short = False
        # Planned opens blocked by their own clearing wave (animals, demand_reserve) leave the
        # spare troops idle while the same row is planned again. Later candidates of this list that
        # fit the same troop budget on their own may open instead, one per blocked planned row.
        original_plan_open_ids = set(plan_open_ids)
        substitute_ids: set[str] = set()
        substitute_tried: set[str] = set()
        substitute_budget = 0
        list_candidates = sorted(
            [
                item for item in (by_list.get(list_id, []) if phase == "clear" else rows)
                if not item.get("active") and actions.get(row_key(item)) == "candidate"
                and not (phase == "clear" and (
                    row_key(item) in (state.get("clear_queue") or {})
                    or row_key(item) in closed_now
                    or row_key(item) in followed_this_round))
            ],
            key=lambda item: (troop_ledger.distance_of(item), row_key(item)),
        )
        if phase == "clear":
            queue = state.setdefault("clear_queue", {})
            substitute_ids.update(k for k in plan_open_ids if (queue.get(k) or {}).get("substitute"))
            original_plan_open_ids = plan_open_ids - substitute_ids

            def clear_order(item):
                q = queue.get(row_key(item)) or {}
                return (float(q.get("attempted_at") or 0) > 0,
                        troop_ledger.distance_of(item), row_key(item))
            to_clear.sort(key=clear_order)
        else:
            to_clear.sort(key=lambda item: (troop_ledger.distance_of(item), row_key(item)))

        plan_open_keys = {row_key(item) for item in plan_open}
        direct_pending: list[dict] = []
        direct_decided: dict[str, float] = {}
        opened_inactive: set[str] = set()

        def flush_direct(force: bool = False) -> None:
            nonlocal left_page
            if not direct_pending or (not force and len(direct_pending) < REOPEN_BATCH_SIZE):
                return
            batch = sorted(direct_pending, key=lambda item: (troop_ledger.distance_of(item), row_key(item)))
            direct_pending.clear()
            if left_page:
                open_farm_lists(page, fresh=True)
                left_page = False
            changed_direct = False
            try:
                for item in batch:
                    k = row_key(item)
                    if item.get("active") or k not in direct_reopen_keys:
                        continue
                    lane.yield_to_send()
                    from travian.modules.farm_manager import role as _manager_role
                    with _manager_role("manager"):
                        ok_open = activate_slot(page, int(item["list_id"]), item["slot_id"])
                    if not ok_open:
                        try:
                            from travian.modules.farm_list_ui import scroll_slot_into_dom
                            scroll_slot_into_dom(page, int(item["list_id"]), item["slot_id"])
                            with _manager_role("manager"):
                                ok_open = activate_slot(page, int(item["list_id"]), item["slot_id"])
                        except Exception:
                            ok_open = False
                    if not ok_open:
                        alerts.every("close_failed", k, f"直接重開打不開：{_describe(farm_list, item)}")
                        continue
                    opened_at = time.time()
                    item["active"] = True
                    opened_inactive.add(k)
                    state["closed"].pop(k, None)
                    state["grace"].pop(k, None)
                    state["follow_after"].pop(k, None)
                    state.setdefault("clear_queue", {}).pop(k, None)
                    record_row_opened(state, k, opened_at)
                    stats["opened"] += 1
                    changed_direct = True
                    latency = max(0.0, opened_at - direct_decided.get(k, opened_at))
                    print(
                        f"[{_bs.stamp(opened_at)}] farm reopen direct {farm_list.get('name')} {item['x']}|{item['y']} -> opened "
                        f"distance={item.get('distance')} latency={latency:.2f}s",
                        flush=True,
                    )
            finally:
                if changed_direct:
                    _save_rules(state)

        def queue_substitute(blocked_slot) -> None:
            nonlocal substitute_budget
            if substitute_budget <= 0 or plan is None:
                return
            total = plan.get("total") or {}
            if not total:
                return
            factor_, level_ = speed_inputs(state, village_key, now)
            base = [item for item in village_rows if item.get("active")]
            seen_ = {row_key(item) for item in base}
            base += [item for item in opened if not item.get("active") and row_key(item) not in seen_]
            # plan["total"] was computed before this round's clearing waves left home. Those
            # troops are away for hours and are not oasis-usable, so take them off the budget;
            # otherwise a substitute opens on troops that are gone and the next plan closes it.
            total = {
                k: max(0, int(v or 0) - int((clearing_out or {}).get(k, 0) or 0))
                for k, v in total.items()
            }
            queued = {row_key(item) for item in to_clear}
            start = blocked_slot.get("order")
            for cand in list_candidates:
                ckey = row_key(cand)
                if ckey in substitute_tried or ckey in queued or ckey in original_plan_open_ids:
                    continue
                waiting = (state.get("follow_after") or {}).get(ckey)
                if isinstance(waiting, dict) and float(waiting.get("not_before") or 0) > now:
                    continue
                if start is not None and cand.get("order") is not None and cand.get("order") <= start:
                    continue
                if not substitute_fits(base, cand, tribe_for_plan, total, world_speed=world_speed, artifact=factor_, ts_level=level_):
                    continue
                substitute_tried.add(ckey)
                substitute_ids.add(ckey)
                plan_open_ids.add(ckey)
                to_clear.append(cand)
                print(
                    f"farm reopen substitute {farm_list.get('name')} {cand['x']}|{cand['y']} "
                    f"for {blocked_slot['x']}|{blocked_slot['y']}",
                    flush=True,
                )
                return

        tribe_for_plan = tribe_of(village_key)

        def enqueue_clear(item) -> None:
            k = row_key(item)
            queue = state.setdefault("clear_queue", {})
            old = queue.get(k) if isinstance(queue.get(k), dict) else {}
            active = bool(item.get("active"))
            if active and k not in closed_now:
                # Do not leave an unsafe active row available to Start all while clearing waits.
                if not close_row(farm_list, item, "clear_pending", None):
                    print(f"farm clear queue close failed {farm_list.get('name')} {item['x']}|{item['y']}", flush=True)
                    return
                item["active"] = False
            queue[k] = {
                "list_id": list_id,
                "queued_at": float(old.get("queued_at") or time.time()),
                "attempted_at": float(old.get("attempted_at") or 0),
                "planned": k in plan_open_ids,
                "substitute": k in substitute_ids,
                "was_active": bool(active or old.get("was_active")),
            }
            conversion = ((plan or {}).get("deferred_rewrites") or {}).get(k)
            if conversion is None and plan is None:
                conversion = old.get("conversion")
            if conversion and not item.get("active"):
                queue[k]["conversion"] = {
                    "before": dict(conversion["before"]),
                    "troops": dict(conversion["troops"]),
                }
            batch = _rule_batches.get(_execution_id())
            if batch is not None and batch["state"] is state:
                batch["dirty"] = True

        retained_clear: set[str] = set()

        def retain_clear(k: str, why: str) -> None:
            if phase != "clear":
                return
            q = (state.get("clear_queue") or {}).get(k)
            if isinstance(q, dict):
                q["deferred_reason"] = why
                retained_clear.add(k)

        def finish_clear(k: str) -> None:
            if k not in retained_clear:
                state.setdefault("clear_queue", {}).pop(k, None)

        def candidates():
            index = 0
            previous = None
            while index < len(to_clear):
                if previous is not None and phase == "clear":
                    finish_clear(previous)
                    previous = None
                item = to_clear[index]
                if phase == "clear" and clear_budget_exhausted():
                    print(
                        f"farm clear job budget reached list={farm_list.get('id')} "
                        f"remaining={len(state.get('clear_queue') or {})}",
                        flush=True,
                    )
                    return
                if index % REOPEN_BATCH_SIZE == 0:
                    if phase == "open":
                        flush_direct(force=True)
                    if index:
                        batch = _rule_batches.get(_execution_id())
                        if batch and batch["dirty"]:
                            _save_rules(state, force=True)
                    _bs.checkpoint(f"farm_list:oasis_batch:{list_id}:{index}")
                    oasis_cache.prefetch(to_clear[index:index + REOPEN_BATCH_SIZE])
                elif phase == "clear" or index >= len(to_clear) - 1:
                    pass
                index += 1
                if phase == "clear":
                    previous = row_key(item)
                    clear_attempted[0] += 1
                    q = state.setdefault("clear_queue", {}).get(previous)
                    if isinstance(q, dict):
                        q["attempted_at"] = time.time()
                yield item
            if previous is not None and phase == "clear":
                finish_clear(previous)

        for slot in candidates():
            _bs.checkpoint(f"farm_list:oasis:{list_id}:{slot.get('x')}|{slot.get('y')}")
            # floor_short on one row must not skip the rest of the oasis list.
            # Each later row is still tried; a row that cannot be cleared is skipped on its own.
            key = row_key(slot)
            if phase == "clear":
                from travian.modules import target_admission
                admission = target_admission.write_decision(
                    page, slot["x"], slot["y"], operation="open", list_id=int(slot["list_id"]),
                    list_name=str(farm_list.get("name") or ""),
                )
                if admission.blocked:
                    continue
                q = (state.get("clear_queue") or {}).get(key) or {}
                conversion = q.get("conversion") if not slot.get("active") else None
                if conversion:
                    from travian.modules.farm_rules import PLAN_GAP_SECONDS, row_plan_need, steady_troop_need, REOPEN_HEADROOM

                    current_troops = troop_ledger.clean(slot.get("troops"))
                    target = dict(conversion["troops"])
                    if current_troops == target:
                        q.pop("conversion", None)
                    elif current_troops != troop_ledger.clean(conversion.get("before")):
                        # The row was changed by someone else after planning; plan it again.
                        print(f"farm clear conversion dropped {farm_list.get('name')} {slot['x']}|{slot['y']} reason=row_changed", flush=True)
                        continue
                    else:
                        budget = (plan or {}).get("oasis_budget") or {}
                        base = [
                            item for other_id in page_order
                            if kinds.get(other_id) == "oasis"
                            and str((info.get(other_id) or {}).get("village_id") or "") == village_key
                            for item in by_list.get(other_id, [])
                            if item.get("active") or (isinstance((state.get("follow_after") or {}).get(row_key(item)), dict) and (state.get("follow_after") or {})[row_key(item)].get("reactivate"))
                        ]
                        base_keys = {row_key(item) for item in base}
                        for item in opened:
                            if row_key(item) not in base_keys:
                                base.append(item)
                                base_keys.add(row_key(item))
                        options = [target]
                        if tribe in CLEAR_UNIT:
                            from travian.modules.farm_rules import alternative_oasis_troops
                            village_all = [
                                item for other_id in page_order
                                if kinds.get(other_id) == "oasis"
                                and str((info.get(other_id) or {}).get("village_id") or "") == village_key
                                for item in by_list.get(other_id, [])
                            ]
                            options += [
                                opt for opt in alternative_oasis_troops(slot, tribe, village_all, budget)
                                if opt != target
                            ]
                        chosen = None
                        for opt in [current_troops] + options:
                            items = []
                            readable = True
                            for item in base + [dict(slot, troops=opt)]:
                                pn = row_plan_need(item, tribe, PLAN_GAP_SECONDS, world_speed, speed_factor, speed_level)
                                if pn is None:
                                    readable = False
                                    break
                                items.append((item, pn))
                            needed = steady_troop_need(items) if readable else {}
                            if readable and budget and all(
                                n <= int(budget.get(u, 0)) * (1.0 - REOPEN_HEADROOM) for u, n in needed.items()
                            ):
                                chosen = dict(opt)
                                break
                        if chosen is None:
                            retain_clear(key, "conversion_budget")
                            print(
                                f"farm clear deferred {farm_list.get('name')} {slot['x']}|{slot['y']} conversion_budget",
                                flush=True,
                            )
                            continue
                        if chosen != current_troops:
                            left_page = True
                            open_farm_lists(page)
                            if not write_oasis_conversion(slot, chosen):
                                failures = int(q.get("conversion_failures") or 0) + 1
                                q["conversion_failures"] = failures
                                if failures < 3:
                                    retain_clear(key, "conversion_failed")
                                continue
                        q.pop("conversion", None)
                        _save_rules(state)
            # Out of the send lane from the clearing wave until its own single send is stamped.
            hold([key])
            _now_clear = time.time()
            if phase == "open":
                # A row whose raid troops still need conversion is handled only by the
                # clearing job, which converts it through the write gateway first.
                if not slot.get("active") and key in ((plan or {}).get("deferred_rewrites") or {}):
                    enqueue_clear(slot)
                    continue
                _wave = outbound_clearing_wave(state, key, _now_clear)
                if _wave is not None or key in unrecorded_clear_attempts:
                    enqueue_clear(slot)
                    continue
            earlier = outbound_clearing_wave(state, key, _now_clear)
            if earlier is not None and not can_reuse_clearing_wave(
                earlier, slot, (state.get("closed") or {}).get(key), _now_clear
            ):
                print(
                    f"farm clear stale_wave {farm_list.get('name')} {slot['x']}|{slot['y']} "
                    f"lands_in={int(earlier['lands_at'] - _now_clear)}s color={slot_color(slot)}; clearing fresh",
                    flush=True,
                )
                earlier = None
            if earlier is None and key in unrecorded_clear_attempts:
                _u_rec = unrecorded_clear_attempts.get(key)
                _u_at = float((_u_rec.get("at") if isinstance(_u_rec, dict) else _u_rec) or 0)
                if _u_at > 0 and (_now_clear - _u_at) > 3600.0:
                    unrecorded_clear_attempts.pop(key, None)
                    print(
                        f"farm clear expired stale unconfirmed attempt {farm_list.get('name')} "
                        f"{slot['x']}|{slot['y']} age={int(_now_clear - _u_at)}s",
                        flush=True,
                    )
            if earlier is None and key in unrecorded_clear_attempts:
                # An earlier attempt on this row reported "confirm click missed" but the rally point
                # could not confirm whether the wave left. Check the movements before sending again.
                on_way = outgoing_raid_to(page, village_id, int(slot["x"]), int(slot["y"]))
                left_page = True
                if on_way is not False:
                    # Outgoing, or unreadable: do not risk a second clearing wave on this row.
                    print(
                        f"farm clear hold {farm_list.get('name')} {slot['x']}|{slot['y']} "
                        f"after unconfirmed send (outgoing={'yes' if on_way else 'unreadable'})",
                        flush=True,
                    )
                    if on_way is None:
                        continue
                    attempt = unrecorded_clear_attempts.get(key)
                    attempt = attempt if isinstance(attempt, dict) else {"at": attempt}
                    attempted = float(attempt.get("at") or time.time())
                    factor_, level_ = speed_inputs(state, village_key, time.time())
                    leg_ = one_way_seconds(
                        slot.get("distance"),
                        clear_wave_speed(tribe or tribe_of(village_key), slot.get("troops") or {}),
                        world_speed, factor_, level_,
                    )
                    if leg_ is not None and float(leg_) > 0:
                        wave_units = {str(u): int(v or 0) for u, v in (attempt.get("units") or {}).items() if int(v or 0) > 0} or {"t4": 1}
                        record_clearing_wave(
                            state, village_key, key, wave_units,
                            attempted, 2.0 * float(leg_), reopened=not slot.get("active"),
                        )
                    unrecorded_clear_attempts.pop(key, None)
                    _now_retry = time.time()
                    earlier = outbound_clearing_wave(state, key, _now_retry)
                    if earlier is not None and not can_reuse_clearing_wave(
                        earlier, slot, (state.get("closed") or {}).get(key), _now_retry
                    ):
                        earlier = None
                else:
                    unrecorded_clear_attempts.pop(key, None)
            if earlier is not None:
                # Its earlier clearing wave is still on the way to this oasis. Do not send another
                # one; a closed row is switched on again and its follow-up waits for that wave.
                print(
                    f"farm clear reuse {farm_list.get('name')} {slot['x']}|{slot['y']} "
                    f"lands_in={int(earlier['lands_at'] - time.time())}s",
                    flush=True,
                )
                opened.append(slot)
                clear_legs[key] = (
                    float(earlier["sent_at"]),
                    float(earlier["lands_at"]) - float(earlier["sent_at"]),
                    dict(earlier.get("units") or {}),
                    tribe,
                )
                reused_clear.add(key)
                continue
            # patrol "count" is only the fallback wave size when the oasis cannot be read.
            # The clearing cap is off unless patrol "clear_cap" is set to a positive number;
            # clear_wave still keeps the farm-demand reserve (demand_reserve/steady_cap/follow_short).
            fallback_count = int(patrol_state.get("count") or CLEAR_MAX_COUNT)
            cap = patrol_state.get("clear_cap") or None
            cap_text = "none" if cap is None else str(cap)
            dynamic_count = fallback_count
            if phase == "open" and (not patrol_state.get("enabled") or (tribe is not None and tribe not in CLEAR_UNIT)):
                # Even with clearing disabled, a verified empty oasis can reopen directly.
                before_nav = oasis_cache.stats["fallback"]
                try:
                    safe_info = oasis_cache.read(page, int(slot["x"]), int(slot["y"])) or {}
                except Exception:
                    safe_info = {}
                if not oasis_cache.enabled or oasis_cache.stats["fallback"] != before_nav:
                    left_page = True
                safe_animals = [v for v in (safe_info.get("animals") or {}).values() if int(v or 0) > 0]
                if False and not slot.get("active") and slot_color(slot) == "green" and safe_info.get("status") == "ok" and not safe_animals:
                    direct_reopen_keys.add(key)
                    opened.append(slot)
                    direct_pending.append(slot)
                    direct_decided[key] = time.time()
                    flush_direct()
                else:
                    enqueue_clear(slot)
                continue
            if not patrol_state.get("enabled"):
                reason, result = "patrol_off", {}
            elif tribe is not None and tribe not in CLEAR_UNIT:
                reason, result = "tribe_off", {}
            else:
                if phase == "open":
                    smithy_levels, smithy_nav = {}, False
                else:
                    smithy_levels, smithy_nav = smithy_for(village_id, village_key, tribe)
                if smithy_nav:
                    left_page = True
                lane.yield_to_send()
                before_nav = oasis_cache.stats["fallback"]
                try:
                    oasis_info = oasis_cache.read(page, int(slot["x"]), int(slot["y"])) or {}
                except Exception as error:
                    oasis_info = {"status": "unreadable", "reason": type(error).__name__, "animals": {}}
                if not oasis_cache.enabled or oasis_cache.stats["fallback"] != before_nav:
                    left_page = True
                oasis_status = oasis_info.get("status") or "unreadable"
                _live_animals = {
                    k: int(v or 0)
                    for k, v in (oasis_info.get("animals") or {}).items()
                    if int(v or 0) > 0
                }
                if oasis_status == "occupied":
                    print(f"farm clear occupied {farm_list.get('name')} {slot['x']}|{slot['y']}", flush=True)
                    state["ownership"][key] = now
                    alerts.once("ownership", key, f"{_describe(farm_list, slot)}（綠洲已被佔領，未派清兵）")
                    if slot.get("active"):
                        blocked_open.append((slot, "ownership"))
                    elif key in original_plan_open_ids:
                        substitute_budget += 1
                        queue_substitute(slot)
                    elif key in substitute_ids:
                        queue_substitute(slot)
                    continue
                if False and not slot.get("active") and slot_color(slot) == "green" and oasis_status == "ok" and not _live_animals:
                    direct_reopen_keys.add(key)
                    opened.append(slot)
                    direct_pending.append(slot)
                    direct_decided[key] = time.time()
                    if key in substitute_ids:
                        substitute_budget -= 1
                    print(
                        f"farm direct reopen {farm_list.get('name')} {slot['x']}|{slot['y']} "
                        f"distance={slot.get('distance')} color=green animals=0",
                        flush=True,
                    )
                    if len(direct_pending) >= REOPEN_BATCH_SIZE:
                        flush_direct(force=True)
                    continue
                if phase == "open":
                    enqueue_clear(slot)
                    continue
                pre_over_cap = None
                queued_clear = (state.get("clear_queue") or {}).get(key) or {}
                fast_clear = bool(slot.get("active") or (phase == "clear" and queued_clear.get("was_active")))
                if oasis_status == "ok":
                    if tribe is not None:
                        clear_unit = CLEAR_UNIT.get(tribe)
                        slow_preview = None if fast_clear else slowest_cavalry(tribe, slot.get("troops") or {})
                        sm_lvl = int(smithy_levels.get(clear_unit, 0)) if clear_unit else 0
                        ex_lvl = int(smithy_levels.get(slow_preview, 0)) if slow_preview else 0
                        preview_units = {clear_unit: 1} if clear_unit else {}
                        if slow_preview and slow_preview != clear_unit:
                            preview_units[slow_preview] = 1
                        travel_s = one_way_seconds(
                            slot.get("distance"), clear_wave_speed(tribe, preview_units), world_speed, speed_factor, speed_level
                        )
                        sim = solve_oasis_clear(
                            tribe,
                            oasis_info.get("animals"),
                            clear_unit=clear_unit,
                            smithy_level=sm_lvl,
                            extra_unit=slow_preview,
                            extra_smithy_level=ex_lvl,
                            cap=cap,
                            farm_troops=slot.get("troops") or {},
                            smithy_levels=smithy_levels,
                            travel_s=travel_s,
                            oasis_type=oasis_info.get("oasis_type"),
                        )
                        action_tag = "over_cap" if sim["over_cap"] else "send"
                        print(
                            f"farm clear sim village={village_key} {farm_list.get('name')} {slot['x']}|{slot['y']} "
                            f"mode={sim.get('mode')} oasis_type={sim.get('oasis_type')} animals={sim['animals']} buffered={sim.get('buffered_animals')} "
                            f"travel_s={int(travel_s) if travel_s else 0} smithy={smithy_levels} "
                            f"farm_troops={sim.get('farm_troops')} min_n={sim['min_n']} "
                            f"count={sim['count']} surv_at_min={sim.get('surv_at_min')} cap={cap_text} action={action_tag}",
                            flush=True,
                        )
                        if sim["over_cap"]:
                            pre_over_cap = sim
                        else:
                            dynamic_count = sim["count"]
                else:
                    print(
                        f"farm clear oasis unread {farm_list.get('name')} {slot['x']}|{slot['y']} "
                        f"reason={oasis_info.get('reason')}; fallback count={fallback_count}",
                        flush=True,
                    )
                if pre_over_cap is not None:
                    animals_text = format_animals_zh(pre_over_cap["animals"])
                    sig = animals_signature(pre_over_cap["animals"])
                    alerts.once(
                        "clear_over_cap",
                        f"{key}:{sig}",
                        f"{_describe(farm_list, slot)}：{animals_text}，需 {pre_over_cap['count']} 隻，超過上限 {cap_text}",
                    )
                    if slot.get("active"):
                        blocked_open.append((slot, "over_cap"))
                    elif key in original_plan_open_ids:
                        substitute_budget += 1
                        queue_substitute(slot)
                    elif key in substitute_ids:
                        queue_substitute(slot)
                    continue
                bag = pending_need.setdefault(village_key, {})

                def decide(form_tribe, home, slot=slot, bag=bag, dyn=dynamic_count, oinfo=oasis_info, slevels=smithy_levels, fast_clear=fast_clear):
                    rainbow = rainbow_units(form_tribe, village_rows or [slot])
                    count = dyn
                    if tribe is None and oinfo.get("status") == "ok" and form_tribe in CLEAR_UNIT:
                        c_unit = CLEAR_UNIT[form_tribe]
                        s_prev = None if fast_clear else slowest_cavalry(form_tribe, slot.get("troops") or {})
                        sm_l = int(slevels.get(c_unit, 0))
                        ex_l = int(slevels.get(s_prev, 0)) if s_prev else 0
                        p_units = {c_unit: 1}
                        if s_prev and s_prev != c_unit:
                            p_units[s_prev] = 1
                        travel_s2 = one_way_seconds(
                            slot.get("distance"), clear_wave_speed(form_tribe, p_units), world_speed, speed_factor, speed_level
                        )
                        sim2 = solve_oasis_clear(
                            form_tribe,
                            oinfo.get("animals"),
                            clear_unit=c_unit,
                            smithy_level=sm_l,
                            extra_unit=s_prev,
                            extra_smithy_level=ex_l,
                            cap=cap,
                            farm_troops=slot.get("troops") or {},
                            smithy_levels=slevels,
                            travel_s=travel_s2,
                            oasis_type=oinfo.get("oasis_type"),
                        )
                        action_tag2 = "over_cap" if sim2["over_cap"] else "send"
                        print(
                            f"farm clear sim village={village_key} {farm_list.get('name')} {slot['x']}|{slot['y']} "
                            f"mode={sim2.get('mode')} oasis_type={sim2.get('oasis_type')} animals={sim2['animals']} buffered={sim2.get('buffered_animals')} "
                            f"travel_s={int(travel_s2) if travel_s2 else 0} smithy={slevels} "
                            f"farm_troops={sim2.get('farm_troops')} min_n={sim2['min_n']} "
                            f"count={sim2['count']} surv_at_min={sim2.get('surv_at_min')} cap={cap_text} action={action_tag2}",
                            flush=True,
                        )
                        if sim2["over_cap"]:
                            return {"skip": "over_cap", "need": sim2["count"], "cap": cap, "animals": sim2["animals"]}
                        count = sim2["count"]
                    units_guess = {CLEAR_UNIT.get(form_tribe) or "t4": count}
                    slow = None if fast_clear else slowest_cavalry(form_tribe, slot.get("troops") or {})
                    if slow and slow != CLEAR_UNIT.get(form_tribe):
                        units_guess[slow] = 1
                    leg = one_way_seconds(
                        slot.get("distance"), clear_wave_speed(form_tribe, units_guess), world_speed, speed_factor, speed_level
                    )
                    open_oasis = [item for item in village_rows if item.get("active")]
                    seen = {row_key(item) for item in open_oasis}
                    # Rows reopened earlier in this round count too.
                    open_oasis += [item for item in opened if not item.get("active") and row_key(item) not in seen]
                    if not slot.get("active"):
                        open_oasis = open_oasis + [slot]
                    # Non-oasis lists (dead/fat/next target) must not inflate oasis clearing reserves
                    # or steady_cap; oasis clearing protects oasis steady-state and burst demand only.
                    demand = clear_demand(
                        form_tribe, open_oasis, [], None if leg is None else 2 * leg,
                        world_speed=world_speed, artifact=speed_factor, ts_level=speed_level,
                    )
                    demand["total"] = (state.get("plan_total") or {}).get(village_key) or None
                    if plan and plan.get("oasis_budget"):
                        demand["oasis_budget"] = dict(plan["oasis_budget"])
                    demand["clearing_out"] = dict(clearing_out)
                    return clear_wave(form_tribe, slot.get("troops") or {}, home, rainbow, bag, count, demand, include_slowest=not fast_clear)

                lane.yield_to_send()
                result = send_clear_wave(page, village_id=village_id, x=int(slot["x"]), y=int(slot["y"]), decide=decide)
                left_page = True
                if result.get("player"):
                    remember_villages(patrol_state, result["player"])
                reason = "" if result.get("ok") else str(result.get("reason") or "failed")
            if reason == "confirm click missed" and not result.get("movements_read", True):
                # Could not read the rally point: remember the attempt so the next check looks
                # for an outgoing wave to this oasis before sending another clearing wave.
                unrecorded_clear_attempts[key] = {"at": time.time(), "units": dict(result.get("units") or {})}
            if not reason:
                unrecorded_clear_attempts.pop(key, None)
                for unit, value in (slot.get("troops") or {}).items():
                    bag[unit] = bag.get(unit, 0) + int(value or 0)
                opened.append(slot)
                stats["cleared"] += 1
                if key in substitute_ids:
                    substitute_budget -= 1
                for unit_key, unit_value in (result.get("units") or {}).items():
                    clearing_out[unit_key] = clearing_out.get(unit_key, 0) + int(unit_value or 0)
                units = result.get("units") or {}
                tribe = result.get("tribe") or tribe
                departed = time.time()
                leg = result.get("duration")
                if leg is None:
                    factor_, level_ = speed_inputs(state, village_key, now)
                    leg = one_way_seconds(
                        slot.get("distance"), clear_wave_speed(tribe, units), world_speed, factor_, level_
                    )
                clear_legs[key] = (departed, None if leg is None else float(leg), dict(units), tribe)
                if leg is not None and float(leg) > 0:
                    record_clearing_wave(
                        state, village_key, key, units, departed, 2.0 * float(leg), reopened=not slot.get("active")
                    )
                if oasis_info.get("status") == "ok":
                    state.setdefault("clear_meta", {})[key] = {
                        "animals": dict(oasis_info.get("animals") or {}),
                        "travel_s": None if leg is None else float(leg),
                        "at": departed,
                    }
                measured = measured_speed_factor(slot.get("distance"), tribe, units, world_speed, result.get("duration"))
                if measured is not None:
                    remember_speed(state, village_key, now, factor=measured)
                print(
                    f"farm clear {farm_list.get('name')} {slot['x']}|{slot['y']} units={units} "
                    f"reserve={(result.get('decision') or {}).get('reserve')} duration={result.get('duration')}",
                    flush=True,
                )
                continue
            decision = result.get("decision") or {}
            if reason == "in_transit":
                print(
                    f"farm clear deferred {farm_list.get('name')} {slot['x']}|{slot['y']} "
                    f"in_transit unit={decision.get('unit')} have={decision.get('have')} "
                    f"need={decision.get('need')} total={decision.get('total')}",
                    flush=True,
                )
                if slot.get("active"):
                    blocked_open.append((slot, "in_transit"))
                else:
                    retain_clear(key, "in_transit")
                continue
            if reason == "over_cap":
                animals_text = format_animals_zh(decision.get("animals"))
                sig = animals_signature(decision.get("animals"))
                need_n = decision.get("need", cap)
                alerts.once(
                    "clear_over_cap",
                    f"{key}:{sig}",
                    f"{_describe(farm_list, slot)}：{animals_text}，需 {need_n} 隻，超過上限 {cap_text}",
                )
                if slot.get("active"):
                    blocked_open.append((slot, "over_cap"))
                continue
            if reason == "short_clear":
                need_n = decision.get("need", dynamic_count)
                have_n = decision.get("have", 0)
                text = f"清兵兵力不足（需要 {need_n}，在家 {have_n}）"
            else:
                text = CLEAR_SKIP_TEXT.get(reason, reason)
            if decision.get("slowest"):
                text += f"（{unit_label(result.get('tribe') or tribe, decision['slowest'])}）"
            alerts.every("clear_blocked", f"{key}:{reason}", f"{_describe(farm_list, slot)}：{text}")
            detail = ""
            if decision.get("left") is not None:
                detail = f" left={decision.get('left')} need={decision.get('need')}"
            elif decision.get("need") is not None:
                detail = f" have={decision.get('have')} need={decision.get('need')}"
            print(
                f"farm clear skipped {farm_list.get('name')} {slot['x']}|{slot['y']} {reason}{detail}"
                f" reserve={decision.get('reserve')}",
                flush=True,
            )
            if slot.get("active"):
                blocked_open.append((slot, "no_clear"))
            if key in original_plan_open_ids and not slot.get("active") and reason in {
                "demand_reserve", "steady_cap", "short_clear", "over_cap", "follow_short", "missing_slowest",
            }:
                substitute_budget += 1
                queue_substitute(slot)
            elif key in substitute_ids and not slot.get("active") and reason in {
                "demand_reserve", "steady_cap", "short_clear", "over_cap", "follow_short", "missing_slowest",
            }:
                queue_substitute(slot)
            if key in plan_open_ids and reason == "short_clear":
                # short_clear: home has fewer clearing troops than this row's wave. If home is under the
                # floor, no pending row can be cleared; otherwise a cheaper row behind may still go.
                if decision.get("have") is not None and int(decision["have"]) < CLEAR_MIN_COUNT:
                    reopen_floor_short = True
        flush_direct(force=True)
        if left_page:
            open_farm_lists(page, fresh=True)
        for slot, close_reason in blocked_open:
            # An open red row that cannot be cleared would lose the next wave. Switch it off for now.
            close_row(farm_list, slot, close_reason, None)
        plan_open_keys = {row_key(item) for item in plan_open}
        reopened_here = opened_inactive | {row_key(slot) for slot in opened if not slot.get("active")}
        if plan_open:
            left = len([slot for slot in plan_open if row_key(slot) not in reopened_here])
            state.setdefault("open_pending", {})[village_key] = left
        for slot in opened:
            key = row_key(slot)
            if key in direct_reopen_keys:
                continue
            not_before = None
            if key in clear_legs:
                departed, clear_leg, clear_units, clear_tribe = clear_legs[key]
                factor_, level_ = speed_inputs(state, village_key, time.time())
                follow_tribe = clear_tribe or tribe or tribe_of(village_key)
                follow_leg = one_way_seconds(
                    slot.get("distance"), slowest_speed(follow_tribe, slot.get("troops") or {}), world_speed, factor_, level_
                )
                # Compare like with like: both legs from the speed table. The confirm-page duration
                # only says when the clearing wave lands.
                clear_table_leg = one_way_seconds(
                    slot.get("distance"), clear_wave_speed(follow_tribe, clear_units), world_speed, factor_, level_
                )
                _closed_reason = ((state.get("closed") or {}).get(key) or {}).get("reason")
                if (
                    key in reused_clear
                    or slot_color(slot) in ("red", "yellow")
                    or _closed_reason == "clear_incomplete"
                ):
                    # Wait until the clearing wave has actually landed (+ FOLLOW_MARGIN_SECONDS)
                    # and send_due_follows verifies the oasis is safe before activating or sending
                    # the follow-up raid, even when follow_leg >= clear_leg (e.g. Teuton t1 clear
                    # followed by t1+t6 against an oasis where elephants spawn in flight).
                    not_before = follow_delay_until(departed, clear_leg, follow_leg, reused=True)
                elif follow_leg is None or clear_table_leg is None:
                    not_before = follow_delay_until(departed, clear_leg, None)
                elif follow_leg >= clear_table_leg:
                    not_before = None
                else:
                    not_before = follow_delay_until(departed, clear_leg, follow_leg)
                tribe = follow_tribe
            now_open = time.time()
            existing_wait = (state.get("follow_after") or {}).get(key)
            if isinstance(existing_wait, dict) and float(existing_wait.get("not_before") or 0) > (not_before or 0):
                not_before = float(existing_wait["not_before"])
            delayed = not_before is not None and not_before > now_open
            is_bad_sword = slot_color(slot) in ("red", "yellow")
            if delayed and (is_bad_sword or not slot.get("active")):
                # Keep red/yellow and currently closed oasis rows OFF in the game UI while waiting
                # for the clearing wave to land; send_due_follows reactivates at not_before.
                if slot.get("active"):
                    close_row(farm_list, slot, "clearing_wait", None)
                elif (state.get("closed") or {}).get(key, {}).get("reason") != "clearing_wait":
                    state["closed"][key] = {"reason": "clearing_wait", "at": now_open}
                state["follow_after"][key] = {
                    "not_before": float(not_before),
                    "list_id": str(slot["list_id"]),
                    "slot_id": str(slot["slot_id"]),
                    "reactivate": True,
                }
                hold([key])
                existing_grace = (state.get("grace") or {}).get(key)
                if not (isinstance(existing_grace, dict) and existing_grace.get("pending")):
                    open_grace(state, slot, now_open)
                _save_rules(state)
                print(
                    f"farm follow delayed {farm_list.get('name')} {slot['x']}|{slot['y']} "
                    f"until={int(not_before - now_open)}s",
                    flush=True,
                )
                continue
            if not slot.get("active"):
                lane.yield_to_send()
                from travian.modules.farm_manager import role as _manager_role
                with _manager_role("manager"):
                    _open_ok = activate_slot(page, int(slot["list_id"]), slot["slot_id"])
                if not _open_ok:
                    alerts.every("close_failed", key, f"清兵後打不開：{_describe(farm_list, slot)}")
                    continue
                slot["active"] = True
                state["closed"].pop(key, None)
                record_row_opened(state, key, time.time())
                stats["opened"] += 1
                if key in plan_open_keys:
                    alerts.always("plan", f"兵力足夠，清兵後打開 {farm_list.get('name')} ({slot['x']}|{slot['y']})")
            if delayed:
                # The clearing wave (e.g. slower Clubswingers / Resheph) lands after a fast follow-up:
                # the follow-up waits, and stays out of the send lane, until the clearing wave has landed.
                state["follow_after"][key] = {
                    "not_before": float(not_before),
                    "list_id": str(slot["list_id"]),
                    "slot_id": str(slot["slot_id"]),
                }
                hold([key])
                existing_grace = (state.get("grace") or {}).get(key)
                if not (isinstance(existing_grace, dict) and existing_grace.get("pending")):
                    open_grace(state, slot, now_open)
                _save_rules(state)
                print(
                    f"farm follow delayed {farm_list.get('name')} {slot['x']}|{slot['y']} "
                    f"until={int(not_before - now_open)}s",
                    flush=True,
                )
                continue
            follow_single(farm_list, slot, tribe)

    ledgers: dict = {}

    def run_clearing_job() -> None:
        queue = state.setdefault("clear_queue", {})
        disabled = disabled_farm_list_ids(lists)
        current = {row_key(slot): slot for slot in slots}
        expired_planned: list[str] = []
        for key in list(queue):
            slot = current.get(key)
            lid = str(key).split(":", 1)[0]
            if (slot is None or lid in disabled or kinds.get(lid) != "oasis"
                    or key in (state.get("ownership") or {})
                    or key in (state.get("follow_after") or {})):
                queue.pop(key, None)
                continue
            from travian.modules.patrol import sword_color as _cq_sword_color
            if slot.get("active") and _cq_sword_color(slot.get("last_raid_icon")) not in ("red", "yellow"):
                queue.pop(key, None)
                continue
            closed = (state.get("closed") or {}).get(key) or {}
            if not slot.get("active") and closed.get("reason") in ("ownership", "admission", "troops_unavailable", "oasis_coverage"):
                queue.pop(key, None)
                continue
            entry = queue.get(key) or {}
            # A planned reopen (row was not active) is optional: the village manager queued it
            # when the row fitted. If it still has no clearing after CLEAR_PLANNED_MAX_AGE the
            # village cannot afford it; hand it back to the manager as a coverage close so a
            # later pass re-queues it when troops really fit. The row stays closed until cleared.
            if (
                entry.get("planned") and not entry.get("was_active") and not slot.get("active")
                and time.time() - float(entry.get("queued_at") or 0) > CLEAR_PLANNED_MAX_AGE
            ):
                queue.pop(key, None)
                state.setdefault("closed", {})[key] = {"reason": "oasis_coverage", "at": time.time()}
                expired_planned.append(key)
        if expired_planned:
            print(f"farm clear queue returned {len(expired_planned)} stale planned reopens to the manager", flush=True)

        # Round-robin across lists in small batches, prioritizing unattempted red-sword
        # (was_active=True) entries first so no single list can starve other villages.
        for fl, batch in plan_clear_queue_batches(
            lists, by_list, queue, batch_size=REOPEN_BATCH_SIZE,
        ):
            if clear_budget_exhausted():
                break
            with _batch_rules(state):
                oasis_rows(fl, batch, phase="clear")
                state_batch = _rule_batches.get(_execution_id())
                if state_batch is not None:
                    state_batch["dirty"] = True

    def run_trim_job() -> None:
        from travian.modules import troop_gateway
        from travian.modules.manual_farm_optimizer import _edit_manual_slot_troops_ui
        nonlocal ledgers
        queue = state.setdefault("trim_queue", {})
        if not troop_snap.total:
            return
        ledgers = troop_ledger.build_ledgers(
            troop_snap, lists, slots, kinds, state,
            now=time.time() if live_clock else now, world_speed=world_speed,
            patrol_villages=(patrol_state.get("villages") or {}),
        )
        disabled = disabled_farm_list_ids(lists)
        candidates = []
        recalculated = {
            row_key(sl): (led, sl, new)
            for led in ledgers.values()
            for sl, new in led.trimmed
        }
        dropped: dict[str, int] = {}

        def drop(k, why):
            queue.pop(k, None)
            dropped[why] = dropped.get(why, 0) + 1

        current = {row_key(sl): sl for sl in slots}
        village_of = {str(fl["id"]): fl.get("village_id") for fl in lists}
        for k in list(queue):
            sl = current.get(k)
            if sl is None:
                # An incompletely read list must not erase saved work.
                lid = str(k).split(":", 1)[0]
                if lid not in village_of or not by_list.get(lid):
                    continue
                drop(k, "missing")
                continue
            lid = str(sl.get("list_id"))
            if lid in disabled or not sl.get("active"):
                drop(k, "disabled_or_inactive")
                continue
            troops = troop_ledger.clean(sl.get("troops"))
            saved = troop_ledger.clean((queue.get(k) or {}).get("troops"))
            if not troops:
                continue
            vid = village_of.get(lid)
            led = ledgers.get(int(vid)) if vid is not None else None
            if k in recalculated:
                new = dict(recalculated[k][2])
            else:
                new = dict(troops)
                for u, cap in saved.items():
                    if u not in troops or troops[u] <= cap:
                        continue
                    if led is not None and int(led.non_oasis_need.get(u, 0)) <= int(led.non_oasis_budget.get(u, 0)):
                        continue
                    new[u] = cap
            if new == troops:
                drop(k, "already_trimmed_or_capacity_returned")
                continue
            candidates.append((sl, new))
        if dropped:
            print(f"farm trim job dropped {dropped}", flush=True)
        candidates.sort(key=lambda pair: (
            int((queue.get(row_key(pair[0])) or {}).get("attempts") or 0),
            -troop_ledger.distance_of(pair[0]) if troop_ledger.distance_of(pair[0]) != float("inf") else float("-inf"),
        ))

        started = time.monotonic()
        paused = _paused_total()
        done = failed = 0
        try:
            for index, (sl, new) in enumerate(candidates):
                if index and _active_elapsed(started, paused) >= TRIM_JOB_SECONDS:
                    break
                k = row_key(sl)
                lane.yield_to_send()
                unit = next(iter(new))
                with troop_gateway.write_reason("ledger_trim_far_non_oasis"):
                    troop_gateway._local.replacement = None
                    ok, why = _edit_manual_slot_troops_ui(
                        page, int(sl["list_id"]), sl["slot_id"],
                        unit=unit, troops=int(new[unit]), troops_map=dict(new),
                    )
                    replacement = troop_gateway.last_replacement(sl["list_id"], sl["slot_id"])
                    if replacement is not None:
                        sl["slot_id"] = replacement
                if ok:
                    sl["troops"] = dict(new)
                    queue.pop(k, None)
                    done += 1
                else:
                    failed += 1
                    attempts = int((queue.get(k) or {}).get("attempts") or 0) + 1
                    if attempts >= 3:
                        queue.pop(k, None)
                    else:
                        queue[k] = dict(queue.get(k) or {}, attempts=attempts)
                print(
                    f"farm ledger write reason=ledger_trim_far_non_oasis list={sl['list_id']} "
                    f"{sl.get('x')}|{sl.get('y')} troops={new} ok={ok}{'' if ok else ' why=' + str(why)}",
                    flush=True,
                )
                if (index + 1) % REOPEN_BATCH_SIZE == 0:
                    _save_rules(state)
        finally:
            _save_rules(state)
        print(
            f"[{_bs.stamp()}] farm trim job done={done} failed={failed} remaining={len(queue)}",
            flush=True,
        )

    def apply_troop_ledger() -> None:
        """Repair unsendable rows and apply the village ledger before the send lane starts."""
        from travian.modules.farm_rules import PLAN_GAP_SECONDS, row_plan_need
        nonlocal ledgers
        from travian.modules import troop_gateway
        from travian.modules.manual_farm_optimizer import _edit_manual_slot_troops_ui

        if not troop_snap.total:
            ledgers = {}
            return
        disabled = disabled_farm_list_ids(lists)

        def build():
            return troop_ledger.build_ledgers(
                troop_snap, lists, slots, kinds, state,
                now=time.time() if live_clock else now,
                world_speed=world_speed,
                patrol_villages=(patrol_state.get("villages") or {}),
            )

        ledgers = build()
        troop_ledger.save_allocations(ledgers)

        changed = 0
        closed = 0
        open_farm_lists(page)
        try:
            troop_gateway.reconcile_pending(page)
        except Exception as error:
            print(f"troop gateway reconcile failed: {type(error).__name__}: {error}", flush=True)

        def write(sl, new, reason):
            nonlocal changed
            lane.yield_to_send()
            unit = next(iter(new))
            with troop_gateway.write_reason(reason):
                troop_gateway._local.replacement = None
                ok, why = _edit_manual_slot_troops_ui(
                    page, int(sl["list_id"]), sl["slot_id"],
                    unit=unit, troops=int(new[unit]), troops_map=dict(new),
                )
                replacement = troop_gateway.last_replacement(sl["list_id"], sl["slot_id"])
                if replacement is not None:
                    sl["slot_id"] = replacement
            if ok:
                sl["troops"] = dict(new)
                changed += 1
            print(
                f"farm ledger write reason={reason} list={sl['list_id']} {sl.get('x')}|{sl.get('y')} "
                f"troops={new} ok={ok}{'' if ok else ' why=' + str(why)}",
                flush=True,
            )
            return ok

        # Invalid active rows first, plus rows previously closed because their troops were unavailable.
        invalid = []
        pending_repairs = troop_ledger.pending_repair_rows()
        for sl in slots:
            lid = str(sl.get("list_id"))
            fl = info.get(lid) or {}
            closed_info = (state.get("closed") or {}).get(row_key(sl))
            closed_reason = closed_info.get("reason") if isinstance(closed_info, dict) else None
            retry_closed = not sl.get("active") and (
                closed_reason == "troops_unavailable"
                or (closed_reason is None and row_key(sl) in pending_repairs)
            )
            if (not sl.get("active") and not retry_closed) or lid in disabled or fl.get("village_id") is None:
                continue
            if kinds.get(lid) == "holding":
                continue
            supply = troop_ledger.village_supply(int(fl["village_id"]))
            if not supply:
                continue
            # Home snapshot is not a transient reason to close a row. Only source ownership
            # and the village's stable allocation determine whether the configured row is valid.
            total = troop_ledger.clean(supply["total"])
            troops = troop_ledger.clean(sl.get("troops"))
            if retry_closed or not troops or any(total.get(u, 0) < n for u, n in troops.items()):
                invalid.append((sl, fl, supply))

        for sl, fl, supply in invalid:
            lid = str(sl["list_id"])
            current = troop_ledger.clean(sl.get("troops"))
            preferred = {}
            if kinds.get(lid) == "oasis":
                for other in slots:
                    ofl = info.get(str(other.get("list_id"))) or {}
                    if kinds.get(str(other.get("list_id"))) == "oasis" and ofl.get("village_id") == fl.get("village_id"):
                        for u, n in troop_ledger.clean(other.get("troops")).items():
                            preferred[u] = preferred.get(u, 0) + 1
            caps = {u: n for u, n in troop_gateway.limits(supply, str(fl.get("name") or "")).items() if n > 0}
            if kinds.get(lid) == "oasis":
                fixed = troop_ledger.replacement_troops(current, caps, supply.get("home"), supply.get("tribe"), preferred)
                # Never rewrite an oasis row down to one undersized unit.
                if sum(int(v or 0) for v in (fixed or {}).values()) <= 1 and sum(int(v or 0) for v in current.values()) > 1:
                    print(
                        f"farm ledger skip oasis undersize list={lid} {sl.get('x')}|{sl.get('y')} "
                        f"current={current} fixed={fixed}",
                        flush=True,
                    )
                    fixed = dict(current)
                elif sum(int(v or 0) for v in (fixed or {}).values()) == 1 and fixed != current:
                    print(
                        f"farm ledger skip oasis single-unit rewrite list={lid} {sl.get('x')}|{sl.get('y')} "
                        f"current={current} fixed={fixed}",
                        flush=True,
                    )
                    fixed = dict(current)
            else:
                fixed = troop_gateway.normalize(current, supply, str(fl.get("name") or ""))
            was_closed = not sl.get("active")
            already_valid = was_closed and bool(fixed) and troop_ledger.clean(fixed) == current
            ok = already_valid or (bool(fixed) and write(sl, fixed, "repair_unsendable_row"))
            _tier_closed = str(((state.get("closed_lists") or {}).get(lid) or {}).get("reason") or "") == "troop_shortage_tier"
            if ok and was_closed and not _tier_closed and kinds.get(lid) == "farm" and slot_color(sl) not in ("red", "yellow"):
                from travian.modules.target_admission import write_decision
                decision = write_decision(
                    page, sl["x"], sl["y"], operation="open", list_id=int(lid),
                    list_name=str(fl.get("name") or ""),
                )
                if not decision.blocked and activate_slot(page, int(lid), sl["slot_id"]):
                    sl["active"] = True
                    state.get("closed", {}).pop(row_key(sl), None)
                    print(f"farm ledger reopened repaired row list={lid} {sl.get('x')}|{sl.get('y')}", flush=True)
            if not ok and not was_closed:
                if close_row(fl, sl, "troops_unavailable", None):
                    sl["active"] = False
                    closed += 1
                    _save_rules(state)

        ledgers = build()
        troop_ledger.save_allocations(ledgers)

        # Active oasis rows that repeatedly cannot leave: use one available unit from
        # the same village instead of requiring several units simultaneously.
        switched = 0
        switch_started = time.time()
        now_switch = time.time() if live_clock else now
        for vid, led in ledgers.items():
            if not led.total:
                continue
            supply = troop_ledger.village_supply(vid)
            if not supply:
                continue
            tribe = troop_snap.tribe_for(vid)
            candidates = []
            for sl in slots:
                lid = str(sl.get("list_id"))
                fl = info.get(lid) or {}
                if lid in disabled or kinds.get(lid) != "oasis" or str(fl.get("village_id")) != str(vid):
                    continue
                if not sl.get("active"):
                    continue
                k = row_key(sl)
                if k in (state.get("follow_after") or {}) or outbound_clearing_wave(state, k, now_switch):
                    continue
                last = float((state.get("row_sent") or {}).get(k) or 0)
                if last and now_switch - last < 20 * 60:
                    continue
                if not last:
                    continue
                troops = troop_ledger.clean(sl.get("troops"))
                if len(troops) < 1:
                    continue
                if all(int(led.home.get(u, 0)) >= n for u, n in troops.items()):
                    continue
                candidates.append(sl)
            if not candidates:
                continue
            # Rank alternatives by troops home now and by remaining oasis allocation.
            for sl in candidates[:60]:
                if time.time() - switch_started > 180:
                    break
                troops = troop_ledger.clean(sl.get("troops"))
                from travian.modules.dead_farm_combat import get_unit_stats
                def attack(u):
                    try:
                        return float(((get_unit_stats(int(tribe), u) if tribe else None) or {}).get("attack") or 0)
                    except Exception:
                        return 0.0
                needed_attack = sum(attack(u) * n for u, n in troops.items())
                options = []
                for u, home_n in led.home.items():
                    if not troop_ledger.raiding_unit(tribe, u) or int(home_n) <= 0:
                        continue
                    a = attack(u)
                    if a <= 0:
                        continue
                    import math
                    size = max(1, int(math.ceil(needed_attack / a))) if needed_attack else 1
                    p = row_plan_need(dict(sl, troops={u: size}), tribe, PLAN_GAP_SECONDS, world_speed,
                                      *speed_inputs(state, str(vid), now_switch))
                    steady = int((p or {}).get("need", {}).get(u, 0))
                    if int(home_n) >= size and steady <= int(led.oasis_budget.get(u, 0)):
                        options.append((int(home_n), int(led.oasis_budget.get(u, 0)), u, size))
                if not options and len(troops) > 1:
                    # Home troops may all be returning. A single allocated unit still makes the
                    # next dispatch possible without waiting for several unit types together.
                    for u, budget in led.oasis_budget.items():
                        if not troop_ledger.raiding_unit(tribe, u) or attack(u) <= 0:
                            continue
                        size = max(1, int(math.ceil(needed_attack / attack(u)))) if needed_attack else 1
                        plan = row_plan_need(dict(sl, troops={u: size}), tribe, PLAN_GAP_SECONDS, world_speed,
                                             *speed_inputs(state, str(vid), now_switch))
                        steady = int((plan or {}).get("need", {}).get(u, 0))
                        used = int(led.oasis_need.get(u, 0))
                        if size <= int(led.total.get(u, 0)) and used + steady <= int(budget):
                            options.append((0, int(budget) - used, u, size))
                if not options:
                    break
                _, _, u, size = max(options)
                new = {u: size}
                if new != troops and write(sl, new, "oasis_starved_use_available_unit"):
                    switched += 1
                    led.home[u] = max(0, int(led.home.get(u, 0)) - size)

        # Policy A: efficiency-tiered non-oasis farm lists & whole-list troop-shortage toggle.
        # Replaces the old per-row far-trim queue.
        state["trim_queue"] = {}
        trim_queue = []
        trimmed_count = 0
        if not _ran_managers:
         try:
            from travian.config import SERVER as _TIER_SERVER
            from travian.modules import dead_farm_map as _df_map, farm_tier as _farm_tier
            _hauls, _lootable = _farm_tier.load_efficiency_intel(
                _df_map.DEFAULT_DB_PATH, str(_TIER_SERVER).rstrip("/"), now=now
            )
            _tier_plans = {}
            for _vid, _led in sorted(ledgers.items()):
                if not _led.total:
                    continue
                _tr = troop_snap.tribe_for(_vid) or ((patrol_state.get("villages") or {}).get(str(_vid)) or {}).get("tribe")
                _art, _ts = speed_inputs(state, str(_vid), now)
                _tp = _farm_tier.plan_village_tiers(
                    _vid, _led, lists, slots, kinds, state,
                    tribe=_tr,
                    raid_hauls=_hauls,
                    target_lootable=_lootable,
                    world_speed=world_speed,
                    art_factor=_art,
                    ts_level=_ts,
                    disabled_lids=disabled,
                )
                if _tp.moves or _tp.toggles or _tp.desired_list_order:
                    _tier_plans[_vid] = _tp
            if _tier_plans:
                _tstats = _farm_tier.apply_tier_plans(
                    page, _tier_plans, lists, slots, state, lane=lane, now=now
                )
                if (
                    _tstats.get("moved")
                    or _tstats.get("rows_closed")
                    or _tstats.get("rows_opened")
                    or _tstats.get("created_lists")
                    or _tstats.get("reordered")
                ):
                    changed += int(_tstats.get("moved", 0)) + int(_tstats.get("rows_closed", 0)) + int(_tstats.get("rows_opened", 0))
                    _save_rules(state)
                print(f"farm tier summary {_tstats}", flush=True)
         except Exception as _tier_exc:
            print(f"farm tier error: {type(_tier_exc).__name__}: {_tier_exc}", flush=True)

        if changed:
            ledgers = build()
        if trimmed_count or changed:
            # Preserve caps for rows whose write was deferred, while keeping successful caps.
            troop_ledger.save_allocations(ledgers)
            open_farm_lists(page, fresh=True)
            _save_rules(state)
        for vid, led in sorted(ledgers.items()):
            if led.total and (led.oasis_need or led.non_oasis_need):
                print(
                    f"farm ledger village={vid} total={led.total} home={led.home} "
                    f"oasis_budget={led.oasis_budget} non_oasis_budget={led.non_oasis_budget} "
                    f"oasis_need={led.oasis_need} non_oasis_need={led.non_oasis_need} "
                    f"inflight={led.inflight} trimmed={len(led.trimmed)} pressured={led.pressured}",
                    flush=True,
                )
        print(
            f"farm ledger applied changed={changed} trimmed={trimmed_count}/{len(trim_queue)} "
            f"oasis_switched={switched} closed_unsendable={closed}",
            flush=True,
        )

    if job == "clear":
        ledgers = troop_ledger.load_ledgers()
        disabled_lists = disabled_farm_list_ids(lists)
        run_clearing_job()
    elif job == "trim":
        from travian.modules.farm_manager import role as _manager_role
        with _manager_role("manager"):
            run_trim_job()
    else:
        try:
            from travian.modules.farm_manager import role as _manager_role
            with _manager_role("manager"):
                apply_troop_ledger()
        except Exception as error:
            import traceback
            print(f"farm ledger failed: {type(error).__name__}: {error}", flush=True)
            traceback.print_exc()

    if job:
        _save_patrol(patrol_state)
        _save_rules(state)
        print(f"farm oasis cache job={job} {oasis_cache.summary()}", flush=True)
        return {
            "started": False, "checked": True, "startup": startup,
            "lists_skipped": skipped, "patrol": patrol_state, "farm_lists": lists, **stats,
        }

    if startup:
        # Plan every village first and hold its excess rows, then the send lane starts; the closes follow.
        planned: set[str] = set()
        for list_id in page_order:
            farm_list = info.get(list_id) or {}
            village_id = farm_list.get("village_id")
            if kinds.get(list_id) == "oasis" and village_id and str(village_id) not in planned:
                if list_id in disabled_farm_list_ids(lists):
                    continue
                planned.add(str(village_id))
                village_plan(village_id, str(village_id))
    lane.plans_ready.set()

    # Villages switched off by farm.disabled_villages (Peter 2026-12-25: stop 00-1C): keep every
    # row and list, switch active rows off, drop pending follow-ups, and never reopen/clear/send.
    disabled_lists = disabled_farm_list_ids(lists)
    if disabled_lists:
        enforce_disabled_villages(disabled_lists)

    send_due_follows()

    # Fast close pass across all oasis lists before any slow clearing/opening waves run.
    for farm_list in lists:
        key = str(farm_list["id"])
        if key in disabled_lists or kinds.get(key) != "oasis":
            continue
        oasis_rows(farm_list, by_list.get(key, []), closes_only=True)

    ordered_lists = sorted(lists, key=lambda fl: 0 if kinds.get(str(fl["id"])) == "oasis" else 1)
    for farm_list in ordered_lists:
        key = str(farm_list["id"])
        rows = by_list.get(key, [])
        if key in disabled_lists:
            skipped.append({"farm_list": farm_list, "reason": "village_disabled"})
            continue
        if is_holding_list_name(farm_list.get("name")):
            skipped.append({"farm_list": farm_list, "reason": "holding"})
            continue
        if _bs.already_done("farm_lists_done", key):
            continue
        _bs.checkpoint(f"farm_list:list:{key}")
        cover_sends()
        if kinds.get(key) == "oasis":
            oasis_rows(farm_list, rows, phase="open")
        elif kinds.get(key) == "farm":
            farm_rows(farm_list, rows)
        _bs.mark_done("farm_lists_done", key)

    # Direct callers without the persistent scheduler run the same separate clearing phase inline.
    if not separate_jobs and state.get("clear_queue"):
        run_clearing_job()

    # Re-check at the end of the round: reports collected meanwhile may have changed owners or lockouts.
    try:
        from travian.modules import target_admission
        target_admission.invalidate()
        final_admission = target_admission.enforce(page, lists, slots, kinds, state)
        stats["closed"] += len(final_admission["deactivated"])
        by_list = {}
        for slot in slots:
            by_list.setdefault(str(slot.get("list_id")), []).append(slot)
    except Exception as error:
        print(f"farm admission final pass failed: {type(error).__name__}: {error}", flush=True)

    # Peter 2026-12-23: no lingering paused rows. Living-player / ASI / occupied-oasis rows are
    # deleted, zero-haul Natars move to the source village's 觀察 list, every other switched-off
    # row gets an explicit reason in farm_row_disposition.
    try:
        from travian.modules.farm_disposition import run_disposition
        disposition = run_disposition(page, slots, lists, kinds, state, now=time.time())
        if disposition.get("deleted") or disposition.get("moved") or disposition.get("deactivated") or disposition.get("errors"):
            print(
                f"farm disposition deleted={disposition.get('deleted')} moved={disposition.get('moved')} "
                f"deactivated={disposition.get('deactivated')} created={disposition.get('created_lists')} "
                f"errors={disposition.get('errors', [])[:4]} reasons={disposition.get('after_reasons') or disposition.get('reasons')}",
                flush=True,
            )
    except Exception as error:
        print(f"farm disposition failed: {type(error).__name__}: {error}", flush=True)

    # Village farm-list managers: last writers of this check, one plan per village.
    try:
        from travian.modules.farm_manager import run_managers
        run_managers(page, lists, slots, kinds, state)
    except Exception as error:
        print(f"farm manager failed: {type(error).__name__}: {error}", flush=True)

    _save_patrol(patrol_state)
    print(f"farm oasis cache job=check {oasis_cache.summary()}", flush=True)
    print(
        f"farm check startup={startup} closed={stats['closed']} cleared={stats['cleared']} "
        f"opened={stats['opened']} single={stats['single']} parked={len(skipped)}"
        + (
            " parked_lists=" + ",".join(
                f"{item['farm_list'].get('id')}:{item['farm_list'].get('name')}" for item in skipped
            )
            if skipped else ""
        ),
        flush=True,
    )
    return {
        "started": False,
        "checked": True,
        "startup": startup,
        "lists_skipped": skipped,
        "patrol": patrol_state,
        "farm_lists": lists,
        **stats,
    }


def start_all_farm_lists(page) -> dict:
    """Start every list as if none were sent yet (all due)."""
    return start_due_farm_lists(page, last_sent={}, now=time.time())


def plan_clear_queue_batches(
    lists: list[dict],
    by_list: dict[str, list[dict]],
    queue: dict[str, dict],
    *,
    batch_size: int = 4,
) -> list[tuple[dict, list[dict]]]:
    """Order clear_queue batches round-robin across lists.

    Priority within each list:
      1. Unattempted entries before previously attempted retries.
      2. Previously active (red/yellow sword closed) oases before planned cold opens.
      3. Oldest queued_at first, then nearest distance.

    Priority across lists:
      1. Lists with unattempted was_active entries first.
      2. Lists with any unattempted entries next.
      3. Oldest unattempted queued_at, then nearest distance.

    One small batch is taken from each list per round-robin pass so a single
    backlogged list (e.g. 36 rows in #1398) can never starve other villages.
    """
    from travian.modules import troop_ledger
    from travian.modules.farm_rules import row_key
    bsz = max(1, int(batch_size or 4))
    groups: list[tuple[tuple, dict, list[dict]]] = []
    for fl in lists or []:
        lid = str(fl["id"])
        rows = [slot for slot in (by_list.get(lid) or []) if row_key(slot) in queue]
        if not rows:
            continue

        def _row_sort_key(slot: dict):
            q = queue.get(row_key(slot)) or {}
            att = float(q.get("attempted_at") or 0) > 0
            was_act = bool(q.get("was_active"))
            qat = float(q.get("queued_at") or 0)
            return (att, not was_act, qat, troop_ledger.distance_of(slot), row_key(slot))

        rows.sort(key=_row_sort_key)
        unatt_rows = [r for r in rows if float((queue.get(row_key(r)) or {}).get("attempted_at") or 0) <= 0]
        has_unatt_active = any(bool((queue.get(row_key(r)) or {}).get("was_active")) for r in unatt_rows)
        has_unatt = bool(unatt_rows)
        ref_rows = unatt_rows or rows
        oldest_q = min(float((queue.get(row_key(r)) or {}).get("queued_at") or 0) for r in ref_rows)
        min_dist = min(troop_ledger.distance_of(r) for r in ref_rows)
        groups.append(((not has_unatt_active, not has_unatt, oldest_q, min_dist, lid), fl, rows))

    groups.sort(key=lambda g: g[0])
    chunks_by_group = [
        (fl, [rows[i:i + bsz] for i in range(0, len(rows), bsz)])
        for _, fl, rows in groups
    ]
    out: list[tuple[dict, list[dict]]] = []
    round_idx = 0
    while True:
        added = False
        for fl, chunks in chunks_by_group:
            if round_idx < len(chunks):
                out.append((fl, chunks[round_idx]))
                added = True
        if not added:
            break
        round_idx += 1
    return out
