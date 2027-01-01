"""Dead-farm automation: daily map.sql sync, 2-stage scouting, probe-first efficiency tiering.

Strictly guarded behind dead_farm.enabled (default False) AND dead_farm.dry_run (default True)
so no real scouts or farm-list edits happen in-game until explicitly enabled.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from travian.browser_scheduler import ui_operation as _scheduled_ui_operation
from travian.config import SERVER
from travian.browser_scheduler import checkpoint as _bs_checkpoint
from travian.keyboard import button
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_planner import (
    PerVillagePlan,
    VillageSupply,
    parse_csv_tokens,
    plan_per_village_dead_farms,
    select_scout_village_for_raider,
)
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_NON_SCOUT,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUT_FAILED_INACTIVE,
    apply_scout_report,
    parse_scout_report_html,
    plan_next_scouts,
)
from travian.modules.dead_farm_sync import TieredSyncPlan, build_tiered_sync_plan, efficiency_bucket_names
from travian.modules.runtime_config import get_param
from travian.modules import troop_gateway as _troop_gateway
from travian.store import update

name = "dead_farm"

# Light probe wave for auto-dead-probe targets not yet proven by a green raid with loot.
PROBE_UNPROVEN_MAX_TROOPS = 10
PROBE_UNPROVEN_SMALL_TROOPS = 5
# Consecutive green raids with haul 0 (carry > 0) before a probe target is parked as zero_haul_cranny.
ZERO_HAUL_LOCK_RAIDS = 2
DEFAULT_DB_PATH = Path("data/dead_farms.sqlite3")


def is_enabled(config: dict) -> bool:
    return bool(get_param(config, "dead_farm.enabled"))


TRIGGER_PATH = Path(__file__).resolve().parents[2] / "data" / "trigger_dead_farm"


def trigger_requested() -> bool:
    """External trigger file. bot_config is cached in memory, so editing clocks there is ignored."""
    try:
        return TRIGGER_PATH.is_file()
    except OSError:
        return False


def consume_trigger() -> None:
    try:
        TRIGGER_PATH.unlink()
    except FileNotFoundError:
        return
    except OSError as error:
        print(f"dead_farm: trigger file not removed: {error}", flush=True)


def run(config: dict, now: float) -> dict | None:
    if not is_enabled(config):
        return None
    if trigger_requested():
        return {"function": "dead_farm", "params": {"action": "cycle"}}
    if now < float(config.get("clocks", {}).get("dead_farm") or 0):
        return None
    return {"function": "dead_farm", "params": {"action": "cycle"}}


def telegram_menu(config: dict):
    enabled = is_enabled(config)
    dry_run = bool(get_param(config, "dead_farm.dry_run"))
    raid_v = str(get_param(config, "dead_farm.raid_villages") or "全部")
    scout_v = str(get_param(config, "dead_farm.scout_villages") or "自動")
    return [
        [
            button(f"死羊自動：{'開' if enabled else '關'}", "au:df:" + ("0" if enabled else "1")),
            button(f"乾跑模式：{'開' if dry_run else '關'}", "au:dfdry:" + ("0" if dry_run else "1")),
        ],
        [button(f"加羊村：{raid_v}｜偵察村：{scout_v}", "au:dfn")],
    ]


def resolve_command(data: str, session: dict):
    if data == "au:dfn":
        return {"type": "menu", "menu": "automations"}
    parts = data.split(":")
    if parts[:2] == ["au", "df"] and len(parts) == 3:
        enabled = parts[2] == "1"

        def mutate(config):
            config.setdefault("params", {}).setdefault("dead_farm", {})["enabled"] = enabled
            config.setdefault("automations", {}).setdefault("dead_farm", {})["enabled"] = enabled
            if enabled:
                config.setdefault("clocks", {})["dead_farm"] = 0

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    if parts[:2] == ["au", "dfdry"] and len(parts) == 3:
        dry = parts[2] == "1"

        def mutate(config):
            config.setdefault("params", {}).setdefault("dead_farm", {})["dry_run"] = dry

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    return None



_MISSING_TARGET_MARKERS = ("沒有村莊", "没有村庄", "no village", "does not exist", "不存在")


def _is_missing_target_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(m in low for m in _MISSING_TARGET_MARKERS)


def _visible_send_error(page) -> str:
    try:
        loc = page.locator(".error, .errorMessage")
        for i in range(min(loc.count(), 5)):
            item = loc.nth(i)
            if item.is_visible():
                msg = (item.inner_text() or "").strip()
                if msg:
                    return msg[:120]
    except Exception:
        pass
    return ""


_SCOUT_SEND_FAILURES: dict[tuple[str, int], int] = {}
_CATA_SKIP_UNTIL: dict[tuple[str, int], float] = {}
_CATA_RETRY_AT: dict[tuple[str, int], float] = {}


def send_scout_wave(
    page,
    *,
    source_village_id: int,
    target_x: int,
    target_y: int,
    scout_unit: str,
    scout_count: int = 1,
    mode: str = SCOUT_MODE_DEFENSE,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Dispatch a Stage-1 (defense) or Stage-2 (resources) scout wave via rally point.

    In dry_run=True mode (default), performs zero browser actions and returns the planned payload.
    """
    payload = {
        "source_village_id": int(source_village_id),
        "target_x": int(target_x),
        "target_y": int(target_y),
        "scout_unit": str(scout_unit),
        "scout_count": max(1, int(scout_count)),
        "mode": str(mode),
        "dry_run": bool(dry_run),
        "sent": False,
    }
    if dry_run or page is None:
        return payload

    from travian.modules.patrol import _click_locator, _goto, _send_url, _set_input

    _goto(page, _send_url(source_village_id))
    field = page.locator(f'input[name="{scout_unit}"], input[name$="[{scout_unit}]"]')
    if field.count() == 0:
        payload["error"] = f"scout unit input missing: {scout_unit}"
        return payload
    _set_input(field.first, str(max(1, int(scout_count))))
    form = field.first.locator("xpath=ancestor::form[1]")
    x_box = form.locator('input[name="x"], input[name="xCoord"]')
    y_box = form.locator('input[name="y"], input[name="yCoord"]')
    if x_box.count() == 0 or y_box.count() == 0:
        payload["error"] = "coordinate inputs missing"
        return payload
    _set_input(x_box.first, str(int(target_x)))
    _set_input(y_box.first, str(int(target_y)))
    raid_radio = form.locator('input[name="eventType"][value="4"], input[name="c"][value="4"]')
    if raid_radio.count() > 0:
        raid_radio.first.check()
    submit = form.locator("button#btn_ok, button.green, button[type=submit]")
    if submit.count() == 0 or not _click_locator(submit.first):
        payload["error"] = "send submit failed"
        return payload
    page.wait_for_timeout(800)
    # Spy option on confirm page: value="1" resources & troops, value="2" defenses & troops
    spy_val = "2" if mode == SCOUT_MODE_DEFENSE else "1"
    spy_radio = page.locator(
        f'input[name="troops[0][scoutTarget]"][value="{spy_val}"], '
        f'input[name$="[scoutTarget]"][value="{spy_val}"], '
        f'input[name="spy"][value="{spy_val}"]'
    )
    if spy_radio.count() > 0:
        spy_radio.first.check()
    confirm = page.locator("button#confirmSendTroops, button.rallyPointConfirm, button#btn_ok")
    if confirm.count() == 0:
        # Wait up to 5s for a slow confirm page before judging the button missing.
        try:
            confirm.first.wait_for(state="visible", timeout=5000)
        except Exception:
            pass
        confirm = page.locator("button#confirmSendTroops, button.rallyPointConfirm, button#btn_ok")
    if confirm.count() == 0:
        # The game stays on the send form and shows why (e.g. "這個座標沒有村莊" = no village at
        # these coordinates, target deleted). Report that reason instead of "confirm button missing".
        msg = _visible_send_error(page)
        payload["error"] = msg or "confirm button missing"
        if msg and _is_missing_target_error(msg):
            payload["target_missing"] = True
        return payload
    if not _click_locator(confirm.first):
        payload["error"] = "confirm click failed"
        return payload
    page.wait_for_timeout(600)
    error = page.locator(".error, .errorMessage")
    if error.count() > 0:
        try:
            if error.first.is_visible():
                msg = (error.first.inner_text() or "").strip()
                if msg:
                    payload["error"] = msg[:120]
                    return payload
        except Exception:
            pass
    payload["sent"] = True
    return payload


_OUTGOING_SCOUT_CACHE: dict[int, set[tuple[int, int]] | None] = {}


def parse_outgoing_scout_targets(html: str) -> set[tuple[int, int]]:
    """Coordinates of scout waves currently on their way, from the rally point overview."""
    import html as _html
    import re as _re

    out: set[tuple[int, int]] = set()
    parts = _re.split(r'(<table[^>]*class="troop_details[^"]*")', html or "")
    for i in range(1, len(parts), 2):
        if "outSpy" not in parts[i]:
            continue
        body = parts[i + 1].split("</table>")[0]
        m = _re.search(r'troopHeadline">(.*?)</td>', body, _re.S)
        if not m:
            continue
        text = _html.unescape(_re.sub(r"<[^>]+>", " ", m.group(1)))
        text = _re.sub(r"[\u202d\u202c\u200e\u200f]", "", text).replace("\u2212", "-")
        c = _re.search(r"(-?\d+)\s*\|\s*(-?\d+)", text)
        if c:
            out.add((int(c.group(1)), int(c.group(2))))
    return out


def outgoing_scout_targets(page, source_village_id: int, *, refresh: bool = False) -> set[tuple[int, int]] | None:
    """Read outgoing scouts of the scout village. None means the overview could not be read."""
    key = int(source_village_id)
    if not refresh and key in _OUTGOING_SCOUT_CACHE:
        return _OUTGOING_SCOUT_CACHE[key]
    result: set[tuple[int, int]] | None
    try:
        from travian.modules.patrol import _goto

        _goto(page, f"{SERVER}/building?id=16&tt=1&newdid={key}")
        result = parse_outgoing_scout_targets(page.content())
    except Exception as exc:
        print(f"dead_farm: could not read outgoing scouts village={key}: {type(exc).__name__}", flush=True)
        result = None
    _OUTGOING_SCOUT_CACHE[key] = result
    return result



def ingest_scout_reports_html(
    store: DeadFarmStore,
    server: str,
    reports_by_vid: list[tuple[int, str]],
    *,
    config: dict,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Parse scout report HTML pages and advance targets through the 2-stage state machine."""
    cooldown = float(get_param(config, "dead_farm.rescout_cooldown_hours"))
    pending_name = str(get_param(config, "dead_farm.pending_list_name"))
    failed_name = str(get_param(config, "dead_farm.failed_list_name"))
    results = []
    for vid, html in reports_by_vid:
        parsed = parse_scout_report_html(html)
        trans = apply_scout_report(
            store,
            server,
            vid,
            parsed,
            now=now,
            rescout_cooldown_hours=cooldown,
            pending_list_name=pending_name,
            failed_list_name=failed_name,
        )
        results.append({
            "village_id": trans.village_id,
            "previous_state": trans.previous_state,
            "new_state": trans.new_state,
            "reason": getattr(trans, "reason", None) or getattr(trans, "failure_reason", None) or getattr(trans, "note", ""),
        })
    return results





def is_managed_dead_farm_list(list_name: str | None, *, prefix: str = "auto-dead") -> bool:
    """Return True ONLY for bot-managed auto-dead-* farm lists.

    Hard safety invariant: non-auto-dead-* lists (oasis, manual dead/fat/next target, etc.)
    must NEVER be created, edited, deactivated, or deleted by dead-farm automation.
    """
    name = str(list_name or "").strip().lower()
    base = str(prefix or "auto-dead").strip("-").lower() or "auto-dead"
    return name.startswith(f"{base}-")


def fetch_and_ingest_scout_reports(
    page,
    store: DeadFarmStore,
    server: str,
    *,
    config: dict,
    now: float | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Fetch unprocessed scout reports from /report/scouting and advance tracked targets.

    Idempotent by report_id via DeadFarmStore.is_scout_report_processed / mark_scout_report_processed.
    """
    if page is None:
        return []

    from urllib.parse import urljoin
    from travian.modules.patrol import _goto

    ts = time.time() if now is None else float(now)
    map_radius = int(get_param(config, "dead_farm.map_radius"))
    cooldown = float(get_param(config, "dead_farm.rescout_cooldown_hours"))
    pending_name = str(get_param(config, "dead_farm.pending_list_name"))
    failed_name = str(get_param(config, "dead_farm.failed_list_name"))

    scouting_url = f"{server.rstrip('/')}/report/scouting"
    rows: list[dict[str, Any]] = []
    seen_rids: set[str] = set()
    max_pages = max(1, min(5, (int(limit) + 9) // 10 + 1))
    for page_num in range(1, max_pages + 1):
        page_url = scouting_url if page_num == 1 else f"{scouting_url}?page={page_num}"
        try:
            _goto(page, page_url)
            page.wait_for_timeout(700)
            if page_num == 1 and hasattr(page, "locator"):
                # If a partial iconFilter is active on /report/scouting (0 < active < total),
                # some scouting report types are hidden. Clear filters via ?opt=AA== so
                # scout ingestion can never go blind from an in-game filter toggle.
                try:
                    _ftot = int(page.locator("button.iconFilter").count())
                    _fact = int(page.locator("button.iconFilter.iconFilterActive").count())
                    if _ftot > 0 and 0 < _fact < _ftot:
                        print(
                            f"dead_farm: clearing partial /report/scouting filter ({_fact}/{_ftot} active)",
                            flush=True,
                        )
                        _goto(page, f"{scouting_url}?opt=AA==")
                        page.wait_for_timeout(700)
                except Exception:
                    pass
            page_rows = page.evaluate(
                """() => {
                    const out = [];
                    for (const tr of document.querySelectorAll("table#overview tbody tr")) {
                        const cb = tr.querySelector("input[type=checkbox]");
                        const a = tr.querySelector("a[href^='?id='], a[href*='report?id='], a[href*='berichte.php?id=']");
                        if (!a) continue;
                        const href = a.getAttribute("href") || "";
                        let rid = cb ? String(cb.value || "").trim() : "";
                        if (!rid) {
                            const m = href.match(/[?&]id=([^&%|]+)/);
                            rid = m ? m[1] : href;
                        }
                        out.push({ report_id: rid, href: href, text: (a.innerText || "").trim() });
                    }
                    return out;
                }"""
            ) or []
        except Exception as exc:
            if page_num == 1:
                print(f"dead_farm: failed reading scout reports list: {exc}", flush=True)
                return []
            break
        if not isinstance(page_rows, list) or not page_rows:
            break
        new_unprocessed = 0
        added_this_page = 0
        for r in page_rows:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("report_id") or "").strip()
            if not rid or rid in seen_rids:
                continue
            seen_rids.add(rid)
            rows.append(r)
            added_this_page += 1
            if not store.is_scout_report_processed(server, rid):
                new_unprocessed += 1
        if added_this_page == 0 or len(page_rows) < 10 or new_unprocessed == 0 or sum(1 for r in rows if not store.is_scout_report_processed(server, str(r.get("report_id") or ""))) >= limit:
            break

    targets_by_coord: dict[tuple[int, int], int] = {
        (int(t["x"]), int(t["y"])): int(t["village_id"])
        for t in store.list_targets(server)
    }

    ingested: list[dict[str, Any]] = []
    opened = 0
    for row in rows:
        if opened >= limit:
            break
        rid = str(row.get("report_id") or "").strip()
        href = str(row.get("href") or "").strip()
        if not rid or not href:
            continue
        if store.is_scout_report_processed(server, rid):
            continue
        opened += 1
        try:
            detail_url = urljoin(scouting_url, href)
            _goto(page, detail_url)
            page.wait_for_timeout(600)
            html = page.evaluate(
                """() => {
                    const root = document.querySelector("#reportWrapper, .report, #content .contentContainer, #content") || document.body;
                    return root ? root.innerHTML : "";
                }"""
            ) or ""
            parsed = parse_scout_report_html(html, report_id=rid, map_radius=map_radius)
            if parsed.scout_type == SCOUT_MODE_NON_SCOUT:
                print(f"dead_farm: ignoring non-scout report {rid} (sent={parsed.scout_sent})", flush=True)
                store.mark_scout_report_processed(server, rid, target_village_id=None, now=ts)
                continue
            if parsed.target_x is None or parsed.target_y is None:
                print(f"dead_farm: scout report {rid} missing target coords, will retry later", flush=True)
                continue
            matched_vid: int | None = targets_by_coord.get((int(parsed.target_x), int(parsed.target_y)))
            if matched_vid is not None:
                trans = apply_scout_report(
                    store,
                    server,
                    matched_vid,
                    parsed,
                    now=ts,
                    rescout_cooldown_hours=cooldown,
                    pending_list_name=pending_name,
                    failed_list_name=failed_name,
                )
                ingested.append({
                    "report_id": rid,
                    "village_id": trans.village_id,
                    "previous_state": trans.previous_state,
                    "new_state": trans.new_state,
                    "reason": getattr(trans, "reason", None) or getattr(trans, "failure_reason", None) or getattr(trans, "note", ""),
                })
            store.mark_scout_report_processed(server, rid, target_village_id=matched_vid, now=ts)
        except Exception as exc:
            print(f"dead_farm: failed parsing scout report {rid}: {exc}", flush=True)

    return ingested




def parse_raid_overview_rows(rows: list[dict]) -> list[dict[str, Any]]:
    """Parse /report/overview?villageId=... rows into structured raid records."""
    import re as _re

    out: list[dict[str, Any]] = []
    for r in rows or []:
        rid = str(r.get("rid") or "").strip()
        icon_cls = str(r.get("iconCls") or "")
        m = _re.search(r"\biReport(\d+)\b", icon_cls)
        if not rid or not m:
            continue
        code = int(m.group(1))
        if code == 1:
            sword = "green"
        elif code == 2:
            sword = "yellow"
        elif code == 3:
            sword = "red"
        else:
            continue  # skip scout/trade/reinforce reports
        carry_alt = str(r.get("carryAlt") or "")
        cm = _re.search(r"(\d+)\s*/\s*(\d+)", carry_alt)
        haul = int(cm.group(1)) if cm else 0
        cap = int(cm.group(2)) if cm else 0
        out.append({
            "report_id": rid,
            "sword_color": sword,
            "haul_total": haul,
            "carry_capacity": cap,
            "text": str(r.get("text") or ""),
        })
    return out


def fetch_and_ingest_probe_raids(
    page,
    store: DeadFarmStore,
    server: str,
    probe_entries: list[tuple[int, int, str]],
    *,
    now: float | None = None,
    max_targets: int = 80,
) -> int:
    """Ingest raid reports for targets currently in auto-dead-probe / tiered lists into raid_history.

    probe_entries: list of (target_village_id, source_village_id, list_name).
    Idempotent via processed_scout_reports with key 'raid:{report_id}'.
    """
    if page is None or not probe_entries:
        return 0
    from travian.modules.patrol import _goto

    ts = time.time() if now is None else float(now)
    recorded = 0
    seen_tvids: set[int] = set()
    for tvid, svid, lname in probe_entries:
        if tvid in seen_tvids or len(seen_tvids) >= max_targets:
            continue
        seen_tvids.add(tvid)
        try:
            url = f"{server.rstrip('/')}/report/overview?villageId={int(tvid)}"
            _goto(page, url)
            page.wait_for_timeout(500)
            rows = page.evaluate(
                """() => {
                    const out = [];
                    for (const tr of document.querySelectorAll("table#overview tbody tr")) {
                        const cb = tr.querySelector("input[type=checkbox]");
                        const a = tr.querySelector("a[href*='id=']");
                        const icon = tr.querySelector("img.iReport");
                        const carry = tr.querySelector("img.carry, img.reportInfo");
                        if (!a) continue;
                        out.push({
                            rid: cb ? String(cb.value || "").trim() : "",
                            text: (a.innerText || "").trim(),
                            iconCls: icon ? icon.className : "",
                            carryAlt: carry ? (carry.getAttribute("alt") || carry.getAttribute("title") || "") : ""
                        });
                    }
                    return out.slice(0, 15);
                }"""
            ) or []
            for rec in parse_raid_overview_rows(rows):
                if store.record_raid_report(
                    server, int(tvid), rec["report_id"],
                    haul_total=rec["haul_total"],
                    carry_capacity=rec["carry_capacity"],
                    sword_color=rec["sword_color"],
                    farm_list_name=lname,
                    source_village_id=int(svid),
                    now=ts,
                ):
                    recorded += 1
        except Exception as exc:
            print(f"dead_farm: failed reading probe raids for vid={tvid}: {exc}", flush=True)
    return recorded


def _slot_total_booty(slot: dict) -> tuple[int, int] | None:
    """(raids, booty) from the in-game farm-list slot totalBooty, or None when absent."""
    tb = slot.get("total_booty")
    if tb is None:
        tb = slot.get("totalBooty")
    if not isinstance(tb, dict):
        return None
    try:
        return int(tb.get("raids") or 0), int(tb.get("booty") or 0)
    except (TypeError, ValueError):
        return None


def _overlay_report_owners(db, server: str, snaps: dict) -> int:
    """Replace snapshot owner fields with newer lastRaid-report defenders (coord -> snapshot dict)."""
    try:
        from travian.modules.farm_owner_reports import effective_owners
        owners = effective_owners(db.db_path, server)
    except Exception:
        return 0
    changed = 0
    for _xy, snap in (snaps or {}).items():
        try:
            o = owners.get(int(snap.get("village_id")))
        except (TypeError, ValueError):
            continue
        if o and o.get("owner_source") == "report":
            snap["player_id"] = o.get("player_id")
            snap["player_name"] = o.get("player_name") or ""
            snap["alliance_id"] = o.get("alliance_id")
            snap["alliance_name"] = o.get("alliance_name") or ""
            changed += 1
    return changed



def _is_raid_history_list(list_name: str | None) -> bool:
    """auto-dead-* lists plus the manual non-oasis raid lists (dead, dead-h, fat, ...).

    Manual lists are auto-managed too (manual_farm_optimizer), so their lastRaid is raid
    evidence for the same targets. Oasis, scout, waiting and observation lists are excluded.
    """
    if is_managed_dead_farm_list(list_name):
        return True
    low = str(list_name or "").strip().lower()
    if not low or low.startswith("auto-dead"):
        return False
    if "觀察" in low or "山洞大於倉庫" in low or "scout" in low or low in {"auto-dead-waiting"}:
        return False
    if any(tok in low for tok in ("oasis", "wood-crop", "brick-iron", "brick-icon", "spawn", "timer")):
        return False
    return True


def ingest_managed_slot_last_raids(
    store: DeadFarmStore,
    server: str,
    live_farm_lists: list[dict] | None,
    live_slots: list[dict] | None,
    target_vid_by_coord: dict[tuple[int, int], int],
    *,
    now: float | None = None,
    skip_list_names: set[str] | None = None,
    recorded_tvids: set[int] | None = None,
) -> int:
    """Record the live lastRaid of every auto-dead-* slot (all source villages) into raid_history.

    The report-overview ingestion walks targets in farm-list order and stops after
    max_targets unique targets, so lists late in that order (live v=18256 auto-dead-probe /
    auto-dead-1-10) were never read and their raids never reached raid_history. The farm-list
    page data already carries each slot's lastRaid (time, icon, haul, bootyMax), so recording
    it needs no extra page loads and covers every source village. Idempotent per
    (slot_id, raid time) via processed_scout_reports key 'managed_slot_raid:...'.
    """
    from travian.modules.manual_farm_optimizer import (
        _extract_last_raid_booty_max,
        _extract_last_raid_haul,
        _slot_icon_code,
    )
    from travian.modules.patrol import _unix_time

    ts = time.time() if now is None else float(now)
    skip = {n.lower() for n in (skip_list_names or set())}
    lname_by_lid = {
        int(fl["id"]): str(fl.get("name") or "").strip()
        for fl in (live_farm_lists or [])
        if fl.get("id") is not None
    }
    v_by_lid = {
        int(fl["id"]): int(fl["village_id"])
        for fl in (live_farm_lists or [])
        if fl.get("id") is not None and fl.get("village_id") is not None
    }
    recorded = 0
    with store._connect() as conn:
        _raid_seen = {
            str(r[0]) for r in conn.execute(
                "SELECT report_id FROM processed_scout_reports WHERE server=? AND "
                "(report_id LIKE 'raid:%' OR report_id LIKE 'managed_slot_raid:%')", (server,))
        }
    for sl in live_slots or []:
        if sl.get("x") is None or sl.get("y") is None:
            continue
        lid = sl.get("list_id")
        lname = str(sl.get("list_name") or (lname_by_lid.get(int(lid), "") if lid is not None else "")).strip()
        if not _is_raid_history_list(lname) or lname.lower() in skip:
            continue
        xy = (int(sl["x"]), int(sl["y"]))
        tvid = sl.get("target_id") or target_vid_by_coord.get(xy)
        if not tvid:
            continue
        raid_ts = _unix_time(sl.get("raid_at"))
        haul = _extract_last_raid_haul(sl)
        icon = _slot_icon_code(sl)
        if raid_ts is None or haul is None or icon not in ("1", "2", "3"):
            continue
        slot_key = sl.get("slot_id") if sl.get("slot_id") is not None else f"{lid}:{xy[0]}:{xy[1]}"
        key = f"managed_slot_raid:{slot_key}:{int(raid_ts)}"
        if recorded_tvids is not None:
            recorded_tvids.add(int(tvid))
        from travian.modules.farm_owner_reports import _report_id
        rid = _report_id(sl)
        ident = f"raid:{rid}" if rid else key
        if _raid_seen is not None:
            if ident in _raid_seen:
                continue
            _raid_seen.add(ident)
        sword = "green" if icon == "1" else ("yellow" if icon == "2" else "red")
        svid = sl.get("village_id")
        if svid is None and lid is not None:
            svid = v_by_lid.get(int(lid))
        if store.record_raid_report(
            server, int(tvid), rid,
            haul_total=max(0, int(haul)),
            carry_capacity=max(0, int(_extract_last_raid_booty_max(sl))),
            sword_color=sword,
            farm_list_name=lname,
            source_village_id=int(svid) if svid is not None else None,
            sent_troops={k: int(v) for k, v in (sl.get("troops") or {}).items()} or None,
            raided_at=float(raid_ts),
            legacy_key=key,
            now=ts,
        ):
            recorded += 1
    return recorded


def _create_managed_farm_list_ui(page, village_id: int, list_name: str, *, list_prefix: str = "auto-dead") -> bool:
    """Create a new bot-managed auto-dead-* farm list via the game dialog."""
    if not is_managed_dead_farm_list(list_name, prefix=list_prefix):
        raise ValueError(f"Refusing to create non-managed farm list: {list_name!r}")
    from travian.modules.patrol import _click_locator, _set_input

    _dismiss_open_dialogs(page)
    btn = page.locator("button.createFarmList")
    if btn.count() == 0 or not _click_locator(btn.first):
        return False
    # Pick the visible dialog holding input[name="listName"] so a stale/hidden
    # .dialogWrapper cannot trap Locator.evaluate for 30s on create:auto-dead-20+.
    _dlgs = page.locator('.dialogWrapper:has(input[name="listName"]), .dialogV2:has(input[name="listName"]), .dialog:has(input[name="listName"])')
    dlg = getattr(_dlgs, "last", _dlgs.first)
    name_inp = dlg.locator('input[name="listName"]')
    vid_sel = dlg.locator('select[name="villageId"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    for _p in range(40):
        try:
            if name_inp.count() > 0 and vid_sel.count() > 0 and save_btn.count() > 0:
                if not hasattr(name_inp.first, "is_visible") or name_inp.first.is_visible():
                    break
        except Exception:
            pass
        page.wait_for_timeout(100)
    if name_inp.count() == 0 or vid_sel.count() == 0 or save_btn.count() == 0:
        _dismiss_open_dialogs(page)
        return False
    try:
        if hasattr(name_inp.first, "fill"):
            name_inp.first.fill(str(list_name), timeout=5_000)
        else:
            _set_input(name_inp.first, list_name)
        vid_sel.first.select_option(str(int(village_id)))
    except Exception:
        try:
            _set_input(name_inp.first, list_name)
            vid_sel.first.select_option(str(int(village_id)))
        except Exception:
            _dismiss_open_dialogs(page)
            return False
    # Default every newly created farm list to "report only on losses" (只建立有損失的報告)
    only_losses = dlg.locator('input[name="onlyLosses"]')
    if only_losses.count() > 0:
        try:
            if not only_losses.first.is_checked():
                only_losses.first.check(force=True)
        except Exception:
            lbl = dlg.locator('label.checkbox:has(input[name="onlyLosses"])')
            if lbl.count() > 0:
                _click_locator(lbl.first)
    if not _click_locator(save_btn.first):
        page.keyboard.press("Escape")
        return False
    page.wait_for_timeout(800)
    return True


def _enable_only_losses_on_managed_list_ui(
    page,
    list_id: int,
    list_name: str,
    *,
    list_prefix: str = "auto-dead",
    managed_only: bool = True,
) -> bool:
    """Open Edit Farm List dialog for a farm list and enable onlyLosses (only that checkbox is changed)."""
    if managed_only and not is_managed_dead_farm_list(list_name, prefix=list_prefix):
        return False
    from travian.modules.farm_list import _farm_list_wrapper
    from travian.modules.patrol import _click_locator

    _dismiss_open_dialogs(page)
    wrapper = _farm_list_wrapper(page, int(list_id))
    edit_btn = wrapper.locator(".editFarmListName")
    if edit_btn.count() == 0:
        return False
    try:
        edit_btn.first.scroll_into_view_if_needed(timeout=2_000)
    except Exception:
        pass
    if not _click_locator(edit_btn.first):
        try:
            edit_btn.first.click(force=True, timeout=3_000)
        except Exception:
            return False
    page.wait_for_timeout(450)
    dlg = page.locator(".dialogWrapper, .dialogV2, .dialog").first
    only_losses = dlg.locator('input[name="onlyLosses"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    if only_losses.count() == 0 or save_btn.count() == 0:
        _dismiss_open_dialogs(page)
        return False
    try:
        if not only_losses.first.is_checked():
            only_losses.first.check(force=True)
    except Exception:
        lbl = dlg.locator('label.checkbox:has(input[name="onlyLosses"])')
        if lbl.count() > 0:
            _click_locator(lbl.first)
    if not _click_locator(save_btn.first):
        _dismiss_open_dialogs(page)
        return False
    page.wait_for_timeout(450)
    return True


def ensure_managed_lists_only_losses(
    page,
    farm_lists: list[dict],
    *,
    list_prefix: str = "auto-dead",
    max_updates: int = 30,
    managed_only: bool = False,
) -> dict[str, Any]:
    """Ensure every farm list (oasis, manual non-oasis and auto-dead-*) has 'report only on losses' enabled.

    Peter 2026-12-21: the earlier backfill only touched auto-dead-* lists, leaving manual lists
    (scout / wait-scout / next target / 觀察) and the oasis list "oasis" without the setting.
    Only the onlyLosses checkbox is changed; names, villages, slots and default troops are untouched.
    """
    summary: dict[str, Any] = {"updated": 0, "errors": []}
    if page is None:
        return summary
    targets = [
        fl for fl in (farm_lists or [])
        if fl.get("id") is not None
        and (not managed_only or is_managed_dead_farm_list(str(fl.get("name") or "").strip(), prefix=list_prefix))
        and fl.get("only_losses") is False
    ]
    if not targets:
        return summary
    from travian.modules.farm_list import open_farm_lists

    open_farm_lists(page, fresh=True)
    for fl in targets[:max_updates]:
        lid = int(fl["id"])
        lname = str(fl.get("name") or "").strip()
        try:
            ok = _enable_only_losses_on_managed_list_ui(page, lid, lname, list_prefix=list_prefix, managed_only=managed_only)
            if ok:
                summary["updated"] += 1
            else:
                summary["errors"].append(f"only_losses:{lid}:{lname}:ui_failed")
        except Exception as exc:
            summary["errors"].append(f"only_losses:{lid}:{lname}:{exc}")
    return summary


@_scheduled_ui_operation
@_troop_gateway.single_unit_gateway("add")
def _add_slot_to_managed_list_ui(
    page,
    list_id: int,
    list_name: str,
    *,
    x: int,
    y: int,
    unit: str | None,
    troops: int,
    active: bool,
    list_prefix: str = "auto-dead",
) -> bool:
    """Add a single target row to a bot-managed auto-dead-* farm list via the game dialog."""
    if not is_managed_dead_farm_list(list_name, prefix=list_prefix):
        raise ValueError(f"Refusing to add slot to non-managed farm list: {list_name!r}")
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("add", list_name):
        return False
    from travian.modules.target_admission import write_decision
    if write_decision(page, x, y, operation="add", list_id=list_id, list_name=list_name).blocked:
        return False
    from travian.modules.farm_list import _ensure_farm_list_expanded, _farm_list_wrapper
    from travian.modules.patrol import _click_locator, _set_input

    _dismiss_open_dialogs(page)
    _ensure_farm_list_expanded(page, int(list_id))
    wrapper = _farm_list_wrapper(page, int(list_id))
    add_btn = wrapper.locator("td.addTarget")
    if add_btn.count() == 0:
        add_btn = page.locator("td.addTarget")
    from travian.modules.farm_list_ui import find_slot_id_in_dom, wait_dialogs_closed

    if add_btn.count() == 0 or not _click_locator(add_btn.first):
        return False
    dlg = page.locator(".dialogWrapper, .dialogV2, .dialog").first
    x_inp = dlg.locator('input[name="x"]')
    y_inp = dlg.locator('input[name="y"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    for poll_i in range(20):
        if x_inp.count() > 0 and y_inp.count() > 0 and save_btn.count() > 0:
            break
        if poll_i < 19:
            page.wait_for_timeout(60)
    list_sel = dlg.locator('select[name="listId"]')
    if x_inp.count() == 0 or y_inp.count() == 0 or save_btn.count() == 0:
        page.keyboard.press("Escape")
        return False
    if list_sel.count() > 0:
        list_sel.first.select_option(str(int(list_id)))
    _set_input(x_inp.first, str(int(x)))
    _set_input(y_inp.first, str(int(y)))
    unit_key = str(unit)
    unit_inp = dlg.locator(f'input[name="{unit_key}"]')
    if unit_inp.count() == 0:
        page.keyboard.press("Escape")
        return False
    _set_input(unit_inp.first, str(int(troops)))
    _diag = None
    try:
        from travian.automations.add_target_diag import AddTargetDiag

        _diag = AddTargetDiag(page, int(list_id), list_name, x=int(x), y=int(y), unit=unit, troops=troops, active=active)
        _diag.attach()
        _diag.capture_before_save()
    except Exception:
        _diag = None
    if not _click_locator(save_btn.first):
        if _diag is not None:
            _diag.capture_pre_reload()
            _diag.emit("save_click_failed")
        page.keyboard.press("Escape")
        return False
    wait_dialogs_closed(page, max_polls=20, step_ms=60)
    if _diag is not None:
        _diag.capture_after_save()
    if not active:
        from travian.modules import farm_manager as _fm
        _slot = _fm._role_slot()
        _prev_disable = getattr(_slot, "pending_add_disable", False)
        if "pending" in str(list_name or "").lower():
            _slot.pending_add_disable = True
        try:
            from travian.modules.farm_list import (
                deactivate_slot,
                fill_missing_rows,
                list_farm_lists,
                open_farm_lists,
            )
            from travian.modules.patrol import red_sword_slots

            new_sid = None
            for poll_i in range(8):
                new_sid = find_slot_id_in_dom(page, int(list_id), int(x), int(y))
                if new_sid is not None:
                    break
                if poll_i < 7:
                    page.wait_for_timeout(80)
            if new_sid is not None and deactivate_slot(page, int(list_id), new_sid):
                if _diag is not None:
                    _diag.detach()
                return True
            if _diag is not None:
                _diag.capture_pre_reload()
            open_farm_lists(page, fresh=True)
            fls = [f for f in list_farm_lists(page) if int(f.get("id") or 0) == int(list_id)]
            cur_slots = fill_missing_rows(page, fls, red_sword_slots(page))
            for sl in cur_slots:
                if (
                    int(sl.get("list_id") or 0) == int(list_id)
                    and sl.get("x") is not None
                    and sl.get("y") is not None
                    and int(sl["x"]) == int(x)
                    and int(sl["y"]) == int(y)
                    and sl.get("active")
                    and sl.get("slot_id") is not None
                ):
                    deactivate_slot(page, int(list_id), sl["slot_id"])
                    break
        except Exception as exc:
            print(f"dead_farm: failed post-add deactivate for {list_name} {x}|{y}: {exc}", flush=True)
        finally:
            _slot.pending_add_disable = _prev_disable
    # Saving the dialog is not proof the row exists. A false success counted ui_added
    # while lootable targets such as -3|53 stayed absent, and the DB name was later cleared.
    try:
        from travian.modules.farm_list_ui import find_slot_id_in_dom
        found = None
        for _poll in range(6):
            found = find_slot_id_in_dom(page, int(list_id), int(x), int(y))
            if found is not None:
                break
            page.wait_for_timeout(120)
        if found is None:
            # Collapsed or virtualized lists hide rows from the DOM even when the
            # game stored the slot. Reload the farm-list payload before deciding.
            try:
                from travian.modules.farm_list import fill_missing_rows, list_farm_lists, open_farm_lists
                from travian.modules.patrol import red_sword_slots
                if _diag is not None:
                    # Phase 0: capture the game's modal/error text BEFORE the reload wipes it.
                    _diag.capture_pre_reload()
                open_farm_lists(page, fresh=True)
                fls = [f for f in list_farm_lists(page) if int(f.get("id") or 0) == int(list_id)]
                cur_slots = fill_missing_rows(page, fls, red_sword_slots(page))
                for sl in cur_slots or []:
                    if (
                        int(sl.get("list_id") or 0) == int(list_id)
                        and sl.get("x") is not None
                        and sl.get("y") is not None
                        and int(sl["x"]) == int(x)
                        and int(sl["y"]) == int(y)
                    ):
                        found = sl.get("slot_id") or True
                        break
            except Exception as exc:
                print(f"dead_farm: add reload verify failed {list_name} {x}|{y}: {type(exc).__name__}", flush=True)
        if found is None:
            detail = ""
            try:
                detail = page.locator(".dialogWrapper, .dialogV2, .dialog, .error, .errorMessage").all_inner_texts()
                detail = " | ".join(t.strip().replace("\n", " ")[:120] for t in detail if t and t.strip())[:240]
            except Exception:
                detail = ""
            print(f"dead_farm: add not present after save {list_name} {x}|{y} dialog={detail!r}", flush=True)
            if _diag is not None:
                _diag.emit("not_present_after_save")
            return False
    except Exception as exc:
        print(f"dead_farm: add verify failed {list_name} {x}|{y}: {type(exc).__name__}: {exc}", flush=True)
        if _diag is not None:
            _diag.capture_pre_reload()
            _diag.emit("verify_exception")
        return False
    if _diag is not None:
        _diag.detach()
    return True




def _dismiss_open_dialogs(page) -> None:
    """Close any open Travian modal dialog so a failed UI action never blocks later actions."""
    from travian.modules.farm_list_ui import dismiss_open_dialogs

    dismiss_open_dialogs(page)


_SLOT_TROOPS_JS = r"""(slotId) => {
    const script = [...document.scripts].map((n) => n.textContent || "").find((t) => t.includes('"farmLists"'));
    if (!script) return null;
    const marker = "viewData: ";
    const start = script.indexOf(marker);
    if (start < 0) return null;
    let depth = 0, end = start + marker.length;
    for (let i = start + marker.length; i < script.length; i += 1) {
        if (script[i] === "{") depth += 1;
        else if (script[i] === "}") { depth -= 1; if (depth === 0) { end = i + 1; break; } }
    }
    let data;
    try { data = JSON.parse(script.slice(start + marker.length, end)); } catch (e) { return null; }
    for (const fl of ((data.ownPlayer && data.ownPlayer.farmLists) || [])) {
        for (const slot of (fl.slots || fl.targets || [])) {
            if (String(slot.id) !== String(slotId)) continue;
            const raw = slot.troops || slot.units || slot.troopCounts || slot.unitCounts || slot.troop || {};
            const out = {};
            const put = (key, value) => {
                const m = String(key).match(/(\d+)/);
                const c = Number(value && value.count != null ? value.count : value);
                if (!m || !Number.isFinite(c) || c <= 0) return;
                out["t" + m[1]] = (out["t" + m[1]] || 0) + c;
            };
            if (Array.isArray(raw)) raw.forEach((it, idx) => {
                if (it && typeof it === "object") put(it.id || it.unit || it.nr || idx + 1, it.count ?? it.amount ?? it.number);
                else put(idx + 1, it);
            });
            else if (raw && typeof raw === "object") for (const [k, v] of Object.entries(raw)) put(k, v);
            return out;
        }
    }
    return null;
}"""


def _read_slot_troops_from_view(page, slot_id) -> dict[str, int] | None:
    """Troop map of one farm-list slot from the page's embedded viewData (None if unknown)."""
    try:
        res = page.evaluate(_SLOT_TROOPS_JS, str(slot_id))
    except Exception:
        return None
    if not isinstance(res, dict):
        return None
    return {str(k): int(v or 0) for k, v in res.items()}


_SLOT_TROOPS_DOM_JS = r"""(slotId) => {
    const inp = document.querySelector('input[data-slot-id="' + slotId + '"]');
    if (!inp) return null;
    const row = inp.closest('tr.slot');
    if (!row) return null;
    const cell = row.querySelector('td.troops, td.troop');
    if (!cell) return null;
    const out = {};
    for (const icon of cell.querySelectorAll('i[class*="u"], img[class*="u"]')) {
        const cls = icon.className || '';
        const m = cls.match(/\bu(\d+)\b/) || cls.match(/unit[^\d]*(\d+)/i);
        if (!m) continue;
        const unitIdx = ((Number(m[1]) - 1) % 10) + 1;
        const host = icon.parentElement;
        const txt = (host ? host.textContent : '') || '';
        const nm = txt.match(/(\d+)/);
        const cnt = nm ? Number(nm[1]) : 0;
        if (cnt > 0) out['t' + unitIdx] = (out['t' + unitIdx] || 0) + cnt;
    }
    return Object.keys(out).length ? out : null;
}"""


def _read_slot_troops_from_dom(page, list_id: int, slot_id) -> dict[str, int] | None:
    """Read troop counts from the expanded DOM row (unified fast helper)."""
    from travian.modules.farm_list_ui import read_slot_troops_from_dom
    from travian.modules.manual_farm_optimizer import _scroll_slot_into_dom

    return read_slot_troops_from_dom(page, int(list_id), slot_id, scroll_fn=_scroll_slot_into_dom)


@_scheduled_ui_operation
@_troop_gateway.single_unit_gateway("edit")
def _update_slot_troops_ui(
    page,
    list_id: int,
    slot_id,
    list_name: str,
    *,
    x: int,
    y: int,
    unit: str | None,
    troops: int,
    active: bool,
    list_prefix: str = "auto-dead",
    allow_reload: bool = True,
) -> bool:
    """Update a managed slot's unit/troop count via the unified fast DOM-first write layer."""
    if not is_managed_dead_farm_list(list_name, prefix=list_prefix):
        raise ValueError(f"Refusing to update non-managed farm list: {list_name!r}")
    from travian.modules.target_admission import write_decision
    if write_decision(page, x, y, operation="keep" if active else "update", list_id=list_id, list_name=list_name).blocked:
        return False
    from travian.modules.farm_list import _dismiss_context_menu  # noqa: F401
    from travian.modules.farm_list_ui import edit_slot_troops_ui
    from travian.modules.manual_farm_optimizer import (
        _dom_click,
        _edit_entry_dom_click,
        _scroll_slot_into_dom,
        _slot_menu_dom_click,
    )

    unit_key = str(unit)
    want = max(1, int(troops or 1))
    # Unified write helper checks visible dialog (getClientRects), clicks
    # button[type="submit"]:not(.delete), and verifies via _read_slot_troops_from_dom
    # with _read_slot_troops_from_view fallback.
    ok, fail_why = edit_slot_troops_ui(
        page,
        int(list_id),
        slot_id,
        target_map={unit_key: want},
        allow_reload=allow_reload,
        verify_dom=True,
        verify_view_fn=_read_slot_troops_from_view,
        verify_dom_fn=_read_slot_troops_from_dom,
        on_missing_dialog=lambda: _replace_slot_via_delete_ui(
            page,
            list_id,
            slot_id,
            list_name,
            x=x,
            y=y,
            unit=unit_key,
            troops=want,
            active=active,
            list_prefix=list_prefix,
        ),
        scroll_fn=_scroll_slot_into_dom,
        dismiss_dialogs_fn=_dismiss_open_dialogs,
        dom_click_fn=_dom_click,
        menu_dom_click_fn=_slot_menu_dom_click,
        entry_dom_click_fn=_edit_entry_dom_click,
    )
    if not ok:
        print(
            f"dead_farm: update_diag {list_name} {x}|{y} slot={slot_id} reason={fail_why}",
            flush=True,
        )
    return ok


@_troop_gateway.single_unit_gateway("edit")
def _replace_slot_via_delete_ui(
    page,
    list_id: int,
    slot_id,
    list_name: str,
    *,
    x: int,
    y: int,
    unit: str,
    troops: int,
    active: bool,
    list_prefix: str = "auto-dead",
) -> bool:
    """Fallback when the edit dialog exposes no unit inputs: delete the managed slot and re-add it."""
    try:
        dlg = page.locator(".dialogWrapper:visible, .dialogV2:visible, .dialog:visible").first
        if dlg.count() == 0:
            return False
        del_btn = dlg.locator("button.delete")
        if del_btn.count() == 0 or not _click_locator_safe(del_btn.first):
            return False
        page.wait_for_timeout(500)
        confirm = page.locator('.dialogWrapper button.green, .dialogV2 button.green, button.ok')
        if confirm.count() > 0:
            _click_locator_safe(confirm.first)
            page.wait_for_timeout(700)
        _dismiss_open_dialogs(page)
        if page.locator(".dialogWrapper:visible, .dialogV2:visible, .dialog:visible").count() > 0:
            return False
        return _add_slot_to_managed_list_ui(
            page,
            int(list_id),
            list_name,
            x=x,
            y=y,
            unit=unit,
            troops=troops,
            active=active,
            list_prefix=list_prefix,
        )
    finally:
        _dismiss_open_dialogs(page)


def _click_locator_safe(loc) -> bool:
    from travian.modules.patrol import _click_locator

    return bool(_click_locator(loc))


def unproven_probe_wave_size(n_min, wave_troops) -> int:
    """Wave size for an unproven probe: zero-loss passive-defence floor plus a small margin.

    Scouted resources are deliberately NOT an input: they are unverified (cranny / competing
    raiders) and must never size a probe up (live 02 auto-dead-probe -108|-32: unproven, wall 0,
    scout lootable 20,844 -> 25 t4 before this rule).
    """
    floor = max(1, int(n_min or 1))
    want = max(floor, PROBE_UNPROVEN_SMALL_TROOPS)
    limit = max(floor, PROBE_UNPROVEN_MAX_TROOPS)
    cur = int(wave_troops or 0)
    return max(floor, min(cur, want, limit)) if cur > 0 else want


CLUTTER_CLEANUP_MAX_DELETES = 100
CLUTTER_CLEANUP_MAX_SECONDS = 120.0
SYNC_DELETE_MAX_ACTIONS_PER_VILLAGE = 25
SYNC_DELETE_MAX_SECONDS_PER_VILLAGE = 45.0


def _delete_slot_from_managed_list_ui(
    page,
    list_id: int,
    slot_id: Any,
    list_name: str,
    *,
    list_prefix: str = "auto-dead",
    diag_log: list[str] | None = None,
) -> bool:
    """Delete a single target row from a bot-managed auto-dead-* farm list via UI.

    Hard safety invariant: refuses any non-managed list (never deletes manual or oasis rows).
    """
    if not is_managed_dead_farm_list(list_name, prefix=list_prefix):
        return False
    return _delete_slot_ui(page, list_id, slot_id, diag_log=diag_log)


@_scheduled_ui_operation
def _delete_slot_ui(
    page,
    list_id: int,
    slot_id: Any,
    *,
    diag_log: list[str] | None = None,
) -> bool:
    """Delete a single target row from an allowed non-oasis farm list via UI.

    Supports both:
    1. Context-menu delete entry (.contextMenuWrapper button.entry.delete / remove / 刪除)
    2. Travian T4.6 Edit-slot dialog delete button (open Edit -> click button.delete -> confirm)
    Callers MUST enforce list allowlist and running==0 safety invariants before calling.
    """
    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("delete"):
        return False
    from travian.modules.farm_list import _dismiss_context_menu, _ensure_farm_list_expanded
    from travian.modules.manual_farm_optimizer import _dom_click, _scroll_slot_into_dom

    _dismiss_open_dialogs(page)
    _dismiss_context_menu(page)
    if not _ensure_farm_list_expanded(page, int(list_id)):
        if diag_log is not None and len(diag_log) < 3:
            diag_log.append(f"del:not_expanded:{list_id}"); print(f"dead_farm: delete_diag {diag_log[-1]}", flush=True)
        return False
    row = page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])')
    if row.count() == 0:
        _scroll_slot_into_dom(page, int(list_id), slot_id)
    if row.count() == 0:
        if diag_log is not None and len(diag_log) < 3:
            diag_log.append(f"del:row_missing:{list_id}:{slot_id}"); print(f"dead_farm: delete_diag {diag_log[-1]}", flush=True)
        return False

    del_sel = ".contextMenuWrapper button.entry.delete, .contextMenuWrapper button.entry.remove"
    edit_sel = ".contextMenuWrapper button.entry.edit"
    del_btn = None
    edit_btn = None
    for attempt in range(3):
        if attempt:
            _dismiss_context_menu(page)
            page.wait_for_timeout(200)
            if row.count() == 0:
                _scroll_slot_into_dom(page, int(list_id), slot_id)
            if row.count() == 0:
                return True
        menu = row.first.locator("td.openContextMenu a")
        if menu.count() == 0:
            return False
        from travian.modules.farm_list_ui import slot_menu_dom_click

        if not slot_menu_dom_click(page, slot_id):
            try:
                menu.first.scroll_into_view_if_needed(timeout=1_000)
            except Exception:
                pass
            try:
                menu.first.click(timeout=1_500, force=True)
            except Exception:
                if not _dom_click(menu.first):
                    continue
        for _ in range(10):
            page.wait_for_timeout(80)
            cand = page.locator(del_sel)
            if cand.count() > 0:
                del_btn = cand.first
                break
            entries = page.locator(".contextMenuWrapper button.entry")
            if entries.count() > 0:
                for idx in range(min(entries.count(), 8)):
                    txt = (entries.nth(idx).inner_text() or "").strip().lower()
                    cls = (entries.nth(idx).get_attribute("class") or "").lower()
                    if any(tok in txt or tok in cls for tok in ("delete", "remove", "刪除", "移除")):
                        del_btn = entries.nth(idx)
                        break
                if del_btn is not None:
                    break
                ec = page.locator(edit_sel)
                if ec.count() > 0:
                    edit_btn = ec.first
                    break
        if del_btn is not None or edit_btn is not None:
            break

    if del_btn is not None:
        try:
            del_btn.click(timeout=5_000, force=True)
        except Exception:
            if not _dom_click(del_btn):
                _dismiss_context_menu(page)
                return False
    elif edit_btn is not None:
        # Travian T4.6: Delete button lives inside the Edit-slot dialog!
        from travian.modules.farm_list_ui import edit_entry_dom_click

        if not edit_entry_dom_click(page):
            try:
                edit_btn.click(timeout=1_500, force=True)
            except Exception:
                if not _dom_click(edit_btn):
                    _dismiss_context_menu(page)
                    return False
        # Wait for visible dialog and find its delete button
        find_del_js = """() => {
            const visible = (el) => !!(el && (el.offsetParent !== null || el.getClientRects().length));
            const dialogs = [...document.querySelectorAll('.dialogWrapper, .dialogV2, .dialog, [role=dialog]')].filter(visible);
            for (let i = dialogs.length - 1; i >= 0; i--) {
                const dlg = dialogs[i];
                const btns = [...dlg.querySelectorAll('button')].filter(visible);
                for (const b of btns) {
                    const cls = (b.className || '').toLowerCase();
                    const txt = (b.innerText || '').trim().toLowerCase();
                    if (cls.includes('delete') || cls.includes('remove') || txt.includes('delete') || txt.includes('刪除') || txt.includes('移除')) {
                        return b;
                    }
                }
            }
            return null;
        }"""
        dlg_del = None
        for _ in range(20):
            dlg_del = page.evaluate_handle(find_del_js).as_element()
            if dlg_del is not None:
                break
            page.wait_for_timeout(100)
        if dlg_del is None:
            if diag_log is not None and len(diag_log) < 3:
                try:
                    btns_info = page.evaluate("""() => [...document.querySelectorAll('.dialogWrapper button, .dialogV2 button, .dialog button')].map(b => b.className + ':' + (b.innerText || '').trim()).slice(0, 10)""")
                    diag_log.append(f"del:no_dlg_del_btn:{btns_info}"); print(f"dead_farm: delete_diag {diag_log[-1]}", flush=True)
                except Exception:
                    diag_log.append("del:no_dlg_del_btn")
            _dismiss_open_dialogs(page)
            return False
        try:
            dlg_del.click(force=True)
        except Exception:
            try:
                dlg_del.evaluate("el => el.click()")
            except Exception:
                _dismiss_open_dialogs(page)
                return False
    else:
        if diag_log is not None and len(diag_log) < 3:
            try:
                ctx_info = page.evaluate("""() => [...document.querySelectorAll('.contextMenuWrapper button')].map(b => b.className + ':' + (b.innerText || '').trim())""")
                diag_log.append(f"del:no_ctx_btn:{ctx_info}"); print(f"dead_farm: delete_diag {diag_log[-1]}", flush=True)
            except Exception:
                diag_log.append("del:no_ctx_btn")
        _dismiss_context_menu(page)
        return False

    # Handle optional confirmation dialog (Travian T4.6 often shows a confirm modal with red/green/text button)
    find_confirm_js = """() => {
        const visible = (el) => !!(el && (el.offsetParent !== null || el.getClientRects().length));
        const dialogs = [...document.querySelectorAll('.dialogWrapper, .dialogV2, .dialog, [role=dialog]')].filter(visible);
        for (let i = dialogs.length - 1; i >= 0; i--) {
            const dlg = dialogs[i];
            const btns = [...dlg.querySelectorAll('button')].filter(visible);
            for (const b of btns) {
                const cls = (b.className || '').toLowerCase();
                const txt = (b.innerText || '').trim().toLowerCase();
                if (cls.includes('cancel') || cls.includes('close') || txt.includes('取消') || txt.includes('cancel') || txt === '×') {
                    continue;
                }
                if (
                    cls.includes('confirm') || cls.includes('ok') || cls.includes('red') ||
                    cls.includes('green') || cls.includes('delete') ||
                    ['確定', '確認', '刪除', '移除', '是', 'ok', 'yes', 'confirm', 'delete', 'remove'].some((t) => txt.includes(t))
                ) {
                    return b;
                }
            }
        }
        return null;
    }"""
    red_confirm_sel = (
        ".dialogWrapper button.textButtonV2.red, .dialogV2 button.textButtonV2.red, "
        ".dialog button.textButtonV2.red, [role=dialog] button.textButtonV2.red"
    )
    # Wait for confirmation dialog (or immediate slot removal) and click confirm reliably
    for tick in range(24):
        if page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])').count() == 0:
            _dismiss_open_dialogs(page)
            return True
        if tick in (0, 2, 6, 12):
            red_btn = page.locator(red_confirm_sel)
            if red_btn.count() > 0:
                try:
                    red_btn.last.click(timeout=2_000)
                except Exception:
                    try:
                        red_btn.last.evaluate("el => el.click()")
                    except Exception:
                        pass
            else:
                cbtn = page.evaluate_handle(find_confirm_js).as_element()
                if cbtn is not None:
                    try:
                        cbtn.click()
                    except Exception:
                        try:
                            cbtn.evaluate("el => el.click()")
                        except Exception:
                            pass
        page.wait_for_timeout(100)
    if diag_log is not None and len(diag_log) < 3:
        try:
            dlg_dump = page.evaluate("""() => [...document.querySelectorAll('.dialogWrapper button, .dialogV2 button, .dialog button, [role=dialog] button')].map(b => (b.className || '') + ':' + (b.innerText || '').trim()).slice(0, 12)""")
        except Exception:
            dlg_dump = []
        diag_log.append(f"del:still_in_dom:{list_id}:{slot_id}:dlgs={dlg_dump}")
        print(f"dead_farm: delete_diag {diag_log[-1]}", flush=True)
    _dismiss_open_dialogs(page)
    return page.locator(f'tr.slot:has(input[data-slot-id="{slot_id}"])').count() == 0


def enforce_standby_lists_inactive(
    page,
    slots: list[dict],
    farm_lists: list[dict],
    *,
    store: Any = None,
    server: str | None = None,
) -> dict[str, Any]:
    """Guarantee every row on a standby list (auto-dead-waiting / pending / failed) is switched OFF.

    Travian adds new farm-list rows as ACTIVE by default, and a standby row can also be left active
    by an interrupted add/move. Standby lists are holding areas, so any active row there is turned
    off regardless of what the per-target sync plan decided (live 11-Teuton-2C auto-dead-waiting
    2257: (181|-76) active with 2 t1 and farm_send tried to raid from the waiting list).
    """
    summary: dict[str, Any] = {"checked": 0, "deactivated": 0, "errors": []}
    if page is None:
        return summary
    from travian.modules.farm_list import deactivate_slot, open_farm_lists
    from travian.modules.farm_send import is_standby_farm_list

    name_by_lid = {
        int(fl["id"]): str(fl.get("name") or "").strip()
        for fl in (farm_lists or [])
        if fl.get("id") is not None
    }
    todo = []
    for sl in slots or []:
        lid = sl.get("list_id")
        sid = sl.get("slot_id")
        if lid is None or sid is None or not sl.get("active"):
            continue
        lname = str(sl.get("list_name") or name_by_lid.get(int(lid), "")).strip()
        if not is_standby_farm_list(lname):
            continue
        todo.append((int(lid), lname, sid, sl.get("x"), sl.get("y")))
    summary["checked"] = len(todo)
    if not todo:
        return summary
    open_farm_lists(page, fresh=True)
    for lid, lname, sid, x, y in todo:
        try:
            ok = deactivate_slot(page, lid, sid)
            if not ok:
                open_farm_lists(page, fresh=True)
                ok = deactivate_slot(page, lid, sid)
            if ok:
                summary["deactivated"] += 1
                summary.setdefault("rows", []).append(f"{lname}:{x}|{y}")
            else:
                summary["errors"].append(f"standby_deactivate:{lname}:{x}|{y}:failed")
        except Exception as exc:
            summary["errors"].append(f"standby_deactivate:{lname}:{x}|{y}:{type(exc).__name__}")
    return summary


def _slot_has_running_attacks(slot: dict | None) -> bool:
    """Return True if a farm-list slot still has in-flight waves.

    Deleting a slot while waves are in flight breaks Travian's link to the farm list's
    onlyLosses=True setting and floods the inbox with green iReport1 reports until every
    in-flight wave finishes landing. Always deactivate first and delete only once running == 0.
    """
    if not slot:
        return False
    if slot.get("is_running") or slot.get("isRunning"):
        return True
    if slot.get("running_known") is False:
        # Row read from the drawn list (viewData had no slots): in-flight waves are unknown.
        return True
    try:
        return int(slot.get("running") or 0) > 0
    except (TypeError, ValueError):
        return False


def _latest_green_with_haul(sl: dict) -> bool:
    from travian.modules.manual_farm_optimizer import _extract_last_raid_haul

    icon = str(sl.get("icon") or sl.get("raid_class") or "").strip().lower()
    if icon in ("2", "3", "yellow", "red"):
        return False
    if icon not in ("1", "green"):
        return False
    try:
        haul = _extract_last_raid_haul(sl)
    except Exception:
        haul = sl.get("last_raid_haul")
    try:
        return haul is not None and float(haul) > 0
    except (TypeError, ValueError):
        return False


def cleanup_managed_inactive_clutter(
    page,
    slots: list[dict],
    farm_lists: list[dict],
    *,
    waiting_list_name: str = "auto-dead-waiting",
    list_prefix: str = "auto-dead",
    max_deletes: int = 250,
    max_seconds: float = 180.0,
) -> dict[str, Any]:
    """Delete inactive clutter rows from active auto-dead-* lists and legacy failed/pending lists.

    Also deletes rows from auto-dead-waiting whose coordinates are already active in another list.
    Never deletes a slot that still has in-flight waves (preserves onlyLosses=True suppression).
    Hard safety invariant: NEVER deletes from non-auto-dead-* lists (manual or oasis).
    """
    summary: dict[str, Any] = {"deleted": 0, "skipped_running": 0, "by_list": {}, "errors": []}
    if page is None:
        return summary
    from travian.modules.farm_list import open_farm_lists

    name_by_lid = {
        int(fl["id"]): str(fl.get("name") or "").strip()
        for fl in (farm_lists or [])
        if fl.get("id") is not None
    }
    waiting_low = str(waiting_list_name or "auto-dead-waiting").strip().lower()
    active_coords_anywhere: set[tuple[int, int]] = set()
    for sl in slots or []:
        if sl.get("active") and sl.get("x") is not None and sl.get("y") is not None:
            active_coords_anywhere.add((int(sl["x"]), int(sl["y"])))

    candidates: list[tuple[int, str, Any, int, int]] = []
    for sl in slots or []:
        lid = sl.get("list_id")
        sid = sl.get("slot_id")
        if lid is None or sid is None:
            continue
        lname = str(sl.get("list_name") or name_by_lid.get(int(lid), "")).strip()
        if not is_managed_dead_farm_list(lname, prefix=list_prefix):
            continue
        if sl.get("active"):
            continue
        if _slot_has_running_attacks(sl):
            summary["skipped_running"] += 1
            continue
        if lname.lower() != waiting_low and _latest_green_with_haul(sl):
            # Latest report green with loot: the row is productive and the sync re-opens it (or moves
            # it to waiting if it does not fit). Never delete it as inactive clutter.
            summary["skipped_green_haul"] = int(summary.get("skipped_green_haul", 0)) + 1
            continue
        x = int(sl["x"]) if sl.get("x") is not None else 0
        y = int(sl["y"]) if sl.get("y") is not None else 0
        if lname.lower() == waiting_low:
            # Keep waiting rows UNLESS that coordinate is already active in another list
            if (x, y) not in active_coords_anywhere:
                continue
        candidates.append((int(lid), lname, sid, x, y))

    if not candidates:
        return summary

    # Group by list_id so each list is expanded once
    candidates.sort(key=lambda item: (item[0], str(item[2])))
    open_farm_lists(page, fresh=True)
    started = time.monotonic()
    consec_fail = 0
    for lid, lname, sid, x, y in candidates:
        if summary["deleted"] >= max_deletes:
            break
        if max_seconds > 0 and (time.monotonic() - started) >= max_seconds:
            break
        if consec_fail >= 8:
            summary["errors"].append("cleanup:circuit_breaker_tripped")
            break
        try:
            ok = _delete_slot_from_managed_list_ui(page, lid, sid, lname, list_prefix=list_prefix, diag_log=summary.setdefault("diag", []))
            if not ok:
                open_farm_lists(page, fresh=True)
                ok = _delete_slot_from_managed_list_ui(page, lid, sid, lname, list_prefix=list_prefix, diag_log=summary.setdefault("diag", []))
            if ok:
                consec_fail = 0
                summary["deleted"] += 1
                summary["by_list"][lname] = summary["by_list"].get(lname, 0) + 1
            else:
                consec_fail += 1
                summary["errors"].append(f"cleanup:{lname}:{x}|{y}:delete_failed")
        except Exception as exc:
            consec_fail += 1
            summary["errors"].append(f"cleanup:{lname}:{x}|{y}:{exc}")
    return summary


def _order_sync_actions_fairly(
    actions: list[Any],
    *,
    live_slots_here: dict[int, dict] | None = None,
    full_upsize_vids: set[int] | None = None,
    absent_vids: set[int] | None = None,
    waiting_transfer_coords: set[tuple[int, int]] | None = None,
    reserved_add_move: int = 16,
) -> list[Any]:
    """Order non-delete sync actions so routine troop tweaks never starve adds or full-bag upsizes.

    Priority order:
      1. Adds of targets that are not on any live farm list.
      2. Reopen inactive rows that should be active.
      3. Full-bag upsizes (haul_source == 'raid_history_full_upsize').
      4. Waiting-list transfers, then other moves/adds.
      5. Routine troop-count tweaks (update_troops).
    """
    slots_here = live_slots_here or {}
    upsize_set = full_upsize_vids or set()
    absent_set = absent_vids or set()
    waiting_xy = {(int(cx), int(cy)) for cx, cy in (waiting_transfer_coords or set())}
    reopens: list[Any] = []
    upsizes: list[Any] = []
    add_moves: list[Any] = []
    routine_updates: list[Any] = []
    noops: list[Any] = []
    for a in actions:
        act = str(getattr(a, "action", "") or "")
        if act == "noop":
            noops.append(a)
            continue
        vid = int(getattr(a, "village_id", 0) or 0)
        meta = slots_here.get(vid) or {}
        if bool(getattr(a, "active", False)) and meta.get("active") is False:
            reopens.append(a)
        elif act in ("update_troops", "move") and vid in upsize_set:
            upsizes.append(a)
        elif act in ("add", "move"):
            add_moves.append(a)
        elif act == "update_troops":
            routine_updates.append(a)
        else:
            routine_updates.append(a)
    reopens.sort(key=lambda a: (0 if str(a.action) == "update_troops" else 1, -float(a.efficiency_ratio or 0.0), int(a.village_id)))
    upsizes.sort(key=lambda a: (-float(a.efficiency_ratio or 0.0), int(a.village_id)))
    def _is_waiting_transfer(a: Any) -> bool:
        fl = str(getattr(a, "from_list", "") or "").strip().lower()
        xy = (int(getattr(a, "x", 0) or 0), int(getattr(a, "y", 0) or 0))
        return str(a.action) in ("add", "move") and (
            "waiting" in fl or "pending" in fl or xy in waiting_xy
        )

    add_moves.sort(key=lambda a: (
        0 if (str(a.action) == "add" and int(a.village_id) in absent_set)
        else (1 if _is_waiting_transfer(a)
              else (2 if str(a.action) == "move" else 3)),
        -float(a.efficiency_ratio or 0.0),
        int(a.village_id),
    ))
    routine_updates.sort(key=lambda a: (-float(a.efficiency_ratio or 0.0), int(a.village_id)))
    cap = max(0, int(reserved_add_move))
    absent_adds = [a for a in add_moves if str(a.action) == "add" and int(a.village_id) in absent_set]
    other_add_moves = [a for a in add_moves if a not in absent_adds]
    return absent_adds + reopens + upsizes + other_add_moves[:cap] + routine_updates + other_add_moves[cap:] + noops


def apply_tiered_sync_plan(
    page,
    village_id: int,
    sync_plan: TieredSyncPlan,
    *,
    farm_lists: list[dict] | None = None,
    slots: list[dict] | None = None,
    global_existing_coords: set[tuple[int, int]] | None = None,
    dry_run: bool = True,
    max_actions: int = 20,
    list_prefix: str = "auto-dead",
    store: DeadFarmStore | None = None,
    server: str | None = None,
    max_seconds: float = 180.0,
    preserve_order: bool = False,
) -> dict[str, Any]:
    """Apply a TieredSyncPlan to bot-managed auto-dead-* farm lists in-game.

    Hard safety invariants:
    1. NEVER creates, modifies, or deactivates any non-auto-dead-* farm list.
    2. NEVER adds any coordinate (x, y) already present in global_existing_coords
       (across ALL farm lists of ALL villages, active or inactive).
    3. Performs zero UI mutations when dry_run=True or page is None.
    """
    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "created_lists": [],
        "added": 0,
        "added_coords": [],
        "deactivated": 0,
        "deleted": 0,
        "deferred_running": 0,
        "deferred_budget": 0,
        "skipped_non_managed": 0,
        "skipped_dedupe": 0,
        "errors": [],
    }
    if dry_run or page is None:
        return summary

    from travian.modules.farm_manager import is_finder_role as _is_finder_role
    if _is_finder_role():
        _pending_lists = [l for l in (sync_plan.lists_to_create or []) if "pending" in str(l or "").lower()]
        _pending_acts = [
            a for a in (sync_plan.actions or [])
            if getattr(a, "action", None) == "add"
            and "pending" in str(getattr(a, "to_list", "") or "").lower()
        ]
        if not _pending_lists and not _pending_acts:
            return summary
        sync_plan = TieredSyncPlan(lists_to_create=_pending_lists, actions=_pending_acts)

    from travian.modules.farm_list import activate_slot, deactivate_slot, list_farm_lists, open_farm_lists

    existing_coords = global_existing_coords if global_existing_coords is not None else set()
    open_farm_lists(page, fresh=False)
    current_lists = list(farm_lists) if farm_lists is not None else list_farm_lists(page)
    list_id_by_name: dict[str, int] = {
        str(fl.get("name") or "").strip(): int(fl["id"])
        for fl in current_lists
        if fl.get("village_id") == int(village_id) and fl.get("id") is not None and fl.get("name")
    }

    # 1. Create missing managed auto-dead-* lists
    for lname in sync_plan.lists_to_create:
        if not is_managed_dead_farm_list(lname, prefix=list_prefix):
            summary["skipped_non_managed"] += 1
            continue
        if lname in list_id_by_name:
            continue
        try:
            if _create_managed_farm_list_ui(page, int(village_id), lname, list_prefix=list_prefix):
                summary["created_lists"].append(lname)
                open_farm_lists(page, fresh=True)
                current_lists = list_farm_lists(page)
                list_id_by_name = {
                    str(fl.get("name") or "").strip(): int(fl["id"])
                    for fl in current_lists
                    if fl.get("village_id") == int(village_id) and fl.get("id") is not None and fl.get("name")
                }
        except Exception as exc:
            summary["errors"].append(f"create:{lname}:{exc}")

    # Map existing managed slots for this village by (list_name, x, y) -> slot_id
    slot_id_by_key: dict[tuple[str, int, int], Any] = {}
    slot_meta_by_key: dict[tuple[str, int, int], dict[str, Any]] = {}
    name_by_lid = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in current_lists if fl.get("id") is not None}
    vid_by_lid = {
        int(fl["id"]): int(fl["village_id"])
        for fl in current_lists
        if fl.get("id") is not None and fl.get("village_id") is not None
    }
    for sl in slots or []:
        sl_lid = sl.get("list_id")
        sl_vid = sl.get("village_id")
        if sl_vid is None and sl_lid is not None:
            sl_vid = vid_by_lid.get(int(sl_lid))
        if sl_vid != int(village_id):
            continue
        lname = str(sl.get("list_name") or name_by_lid.get(int(sl_lid or 0), "")).strip()
        if not is_managed_dead_farm_list(lname, prefix=list_prefix):
            continue
        if sl.get("x") is not None and sl.get("y") is not None and sl.get("slot_id") is not None:
            skey = (lname, int(sl["x"]), int(sl["y"]))
            slot_id_by_key[skey] = sl["slot_id"]
            raw_t = sl.get("troops")
            if isinstance(raw_t, dict):
                t_sum = sum(int(v or 0) for v in raw_t.values() if int(v or 0) > 0)
            else:
                t_sum = int(raw_t or 0)
            cur_unit = sl.get("unit")
            if isinstance(raw_t, dict):
                pos_units = [str(k) for k, v in raw_t.items() if int(v or 0) > 0]
                if not cur_unit and pos_units:
                    cur_unit = pos_units[0]
            slot_meta_by_key[skey] = {
                "active": bool(sl.get("active")),
                "running": _slot_has_running_attacks(sl),
                "troops": t_sum,
                "unit": cur_unit,
            }

    # 2. Apply slot actions (strictly capped and strictly guarded)
    applied = 0
    consec_del_fail = 0
    from travian.modules.dead_farm_sync import prioritize_tiered_actions
    started_at = time.monotonic()
    ordered_actions = list(sync_plan.actions) if preserve_order else prioritize_tiered_actions(list(sync_plan.actions))
    for act in ordered_actions:
        _bs_checkpoint('dead_farm:for act in ordered_actions:')
        if act.action == "noop":
            continue
        if applied >= max_actions or (max_seconds > 0 and (time.monotonic() - started_at) >= max_seconds):
            # Count only writes that are still needed. Already-present adds and troop
            # updates that already match the live row are not backlog.
            coord_pending = (int(act.x), int(act.y))
            if act.action == "add" and coord_pending in existing_coords:
                summary["skipped_dedupe"] = int(summary.get("skipped_dedupe", 0)) + 1
                continue
            if act.action == "update_troops":
                skey_pending = (act.to_list, act.x, act.y)
                meta_pending = slot_meta_by_key.get(skey_pending) or {}
                if skey_pending in slot_id_by_key:
                    cur_t_pending = int(meta_pending.get("troops") or 0)
                    cur_u_pending = meta_pending.get("unit")
                    unit_changed_pending = bool(act.unit) and bool(cur_u_pending) and str(cur_u_pending) != str(act.unit)
                    wants_active_pending = bool(act.active) and not bool(meta_pending.get("active"))
                    if cur_t_pending == int(act.troops or 0) and not unit_changed_pending and not wants_active_pending:
                        continue
            summary["deferred_budget"] = int(summary.get("deferred_budget", 0)) + 1
            if str(getattr(act, "reason", "") or "") == "absent_lootable_add":
                print(f"dead_farm: absent add deferred {act.x}|{act.y} list={act.to_list}", flush=True)
            continue
        if not is_managed_dead_farm_list(act.to_list, prefix=list_prefix):
            summary["skipped_non_managed"] += 1
            continue
        if act.from_list and not is_managed_dead_farm_list(act.from_list, prefix=list_prefix):
            summary["skipped_non_managed"] += 1
            continue

        coord = (int(act.x), int(act.y))
        if act.action == "add":
            if coord in existing_coords:
                summary["skipped_dedupe"] += 1
                if str(getattr(act, "reason", "") or "") == "absent_lootable_add":
                    print(f"dead_farm: absent add skipped dedupe {act.x}|{act.y} list={act.to_list}", flush=True)
                continue
            lid = list_id_by_name.get(act.to_list)
            if lid is None:
                if str(getattr(act, "reason", "") or "") == "absent_lootable_add":
                    print(f"dead_farm: absent add skipped missing list {act.x}|{act.y} list={act.to_list} village={village_id}", flush=True)
                continue
            try:
                ok = _add_slot_to_managed_list_ui(
                    page,
                    lid,
                    act.to_list,
                    x=act.x,
                    y=act.y,
                    unit=act.unit,
                    troops=act.troops,
                    active=act.active,
                    list_prefix=list_prefix,
                )
                if not ok:
                    _dismiss_open_dialogs(page)
                    open_farm_lists(page, fresh=True)
                    ok = _add_slot_to_managed_list_ui(
                        page,
                        lid,
                        act.to_list,
                        x=act.x,
                        y=act.y,
                        unit=act.unit,
                        troops=act.troops,
                        active=act.active,
                        list_prefix=list_prefix,
                    )
                if ok:
                    existing_coords.add(coord)
                    summary["added"] += 1
                    summary["added_coords"].append(coord)
                    applied += 1
                    if store is not None and server:
                        store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=1 if act.active else 0)
                else:
                    summary["errors"].append(f"add:{act.to_list}:{act.x}|{act.y}:ui_returned_false")
            except Exception as exc:
                summary["errors"].append(f"add:{act.to_list}:{act.x}|{act.y}:{exc}")
        elif act.action == "delete":
            if consec_del_fail >= 3:
                continue
            lid = list_id_by_name.get(act.to_list)
            skey = (act.to_list, act.x, act.y)
            sid = slot_id_by_key.get(skey)
            if lid is None or sid is None:
                continue
            meta = slot_meta_by_key.get(skey) or {}
            if False and meta.get("running"):
                # Removed: the game allows deleting rows whose troops are in transit (Peter 2026-12-30).
                if meta.get("active"):
                    try:
                        if deactivate_slot(page, lid, sid):
                            summary["deactivated"] += 1
                            applied += 1
                            meta["active"] = False
                            if store is not None and server and act.reason != "moved_or_duplicate_on_other_village":
                                store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=0)
                    except Exception as exc:
                        summary["errors"].append(f"delete_defer:{act.to_list}:{act.x}|{act.y}:{exc}")
                summary["deferred_running"] = int(summary.get("deferred_running", 0)) + 1
                continue
            try:
                ok = _delete_slot_from_managed_list_ui(page, lid, sid, act.to_list, list_prefix=list_prefix, diag_log=summary.setdefault("diag", []))
                if not ok:
                    open_farm_lists(page, fresh=True)
                    ok = _delete_slot_from_managed_list_ui(page, lid, sid, act.to_list, list_prefix=list_prefix, diag_log=summary.setdefault("diag", []))
                if ok:
                    consec_del_fail = 0
                    summary["deleted"] = int(summary.get("deleted", 0)) + 1
                    applied += 1
                    if store is not None and server and act.reason != "moved_or_duplicate_on_other_village":
                        _upd_kwargs: dict[str, Any] = {"farm_list_name": "", "slot_active": 0}
                        if act.reason == "unprofitable_below_crop_upkeep":
                            _upd_kwargs["state"] = "paused_unprofitable"
                            _upd_kwargs["fail_reason"] = act.reason
                        store.update_target(server, act.village_id, **_upd_kwargs)
                else:
                    consec_del_fail += 1
                    deactivate_slot(page, lid, sid)
                    summary["errors"].append(f"delete:{act.to_list}:{act.x}|{act.y}:failed")
            except Exception as exc:
                summary["errors"].append(f"delete:{act.to_list}:{act.x}|{act.y}:{exc}")
        elif act.action == "deactivate":
            lid = list_id_by_name.get(act.to_list)
            sid = slot_id_by_key.get((act.to_list, act.x, act.y))
            if lid is None or sid is None:
                continue
            try:
                res = deactivate_slot(page, lid, sid)
                if not res:
                    open_farm_lists(page, fresh=True)
                    res = deactivate_slot(page, lid, sid)
                if res:
                    summary["deactivated"] += 1
                    applied += 1
                    if store is not None and server and act.reason != "moved_or_duplicate_on_other_village":
                        store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=0)
                else:
                    summary["errors"].append(f"deactivate:{act.to_list}:{act.x}|{act.y}:failed")
            except Exception as exc:
                summary["errors"].append(f"deactivate:{act.to_list}:{act.x}|{act.y}:{exc}")
        elif act.action == "move":
            to_lid = list_id_by_name.get(act.to_list)
            if to_lid is None:
                continue
            # Peter 2026-12-30: move with the Edit dialog list dropdown, even while troops are in transit.
            if act.from_list and act.from_list != act.to_list:
                _from_lid = list_id_by_name.get(act.from_list)
                _from_sid = slot_id_by_key.get((act.from_list, act.x, act.y))
                _dest_sid = slot_id_by_key.get((act.to_list, act.x, act.y))
                if _from_lid is not None and _from_sid is not None and _dest_sid is None:
                    from travian.modules.target_admission import write_decision as _wd
                    from travian.modules.farm_list_ui import move_slot_via_edit as _mv
                    if _wd(page, act.x, act.y, operation="move", list_id=to_lid,
                           list_name=act.to_list, target_id=act.village_id).blocked:
                        continue
                    try:
                        _ok, _why = _mv(page, int(_from_lid), _from_sid, int(to_lid))
                    except Exception as exc:
                        _ok, _why = False, type(exc).__name__
                    if _ok:
                        summary["moved"] = int(summary.get("moved", 0)) + 1
                        applied += 1
                        slot_id_by_key[(act.to_list, act.x, act.y)] = _from_sid
                        slot_id_by_key.pop((act.from_list, act.x, act.y), None)
                        _meta = slot_meta_by_key.pop((act.from_list, act.x, act.y), None)
                        if _meta is not None:
                            slot_meta_by_key[(act.to_list, act.x, act.y)] = _meta
                        if act.active and not (_meta or {}).get("active"):
                            activate_slot(page, int(to_lid), _from_sid)
                        elif not act.active and (_meta or {}).get("active"):
                            deactivate_slot(page, int(to_lid), _from_sid)
                        if store is not None and server:
                            store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=1 if act.active else 0)
                        print(f"dead_farm: moved via edit {act.from_list}->{act.to_list} {act.x}|{act.y}", flush=True)
                    else:
                        summary["errors"].append(f"move_edit:{act.from_list}->{act.to_list}:{act.x}|{act.y}:{_why}")
                    continue
            from travian.modules.target_admission import write_decision
            if write_decision(page, act.x, act.y, operation="move", list_id=to_lid,
                              list_name=act.to_list, target_id=act.village_id).blocked:
                continue
            try:
                from_still_present = False
                pending_from_delete: tuple[int, Any, tuple[str, int, int]] | None = None
                if act.from_list and act.from_list != act.to_list:
                    from_lid = list_id_by_name.get(act.from_list)
                    from_key = (act.from_list, act.x, act.y)
                    from_sid = slot_id_by_key.get(from_key)
                    from_meta = slot_meta_by_key.get(from_key) or {}
                    if from_lid is not None and from_sid is not None:
                        if from_meta.get("running"):
                            # Deactivate instead of deleting while waves are in flight so onlyLosses=True is preserved
                            if from_meta.get("active"):
                                if deactivate_slot(page, from_lid, from_sid):
                                    summary["deactivated"] += 1
                                    from_meta["active"] = False
                            summary["deferred_running"] = int(summary.get("deferred_running", 0)) + 1
                            from_still_present = True
                        else:
                            # Atomic move: defer deleting source until destination add/update is verified.
                            pending_from_delete = (int(from_lid), from_sid, from_key)
                existing_to_sid = slot_id_by_key.get((act.to_list, act.x, act.y))
                if existing_to_sid is not None:
                    # Target already sits in to_list: update troops & active state in-place instead of duplicate add
                    to_meta = slot_meta_by_key.get((act.to_list, act.x, act.y)) or {}
                    ok = True
                    want_t = max(1, int(act.troops or 1))
                    if act.active and (int(to_meta.get("troops") or 0) != want_t or (act.unit and str(to_meta.get("unit") or "") != str(act.unit))):
                        ok = _update_slot_troops_ui(
                            page,
                            to_lid,
                            existing_to_sid,
                            act.to_list,
                            x=act.x,
                            y=act.y,
                            unit=act.unit,
                            troops=want_t,
                            active=act.active,
                            list_prefix=list_prefix,
                        )
                    if ok:
                        if act.active and not to_meta.get("active"):
                            activate_slot(page, to_lid, existing_to_sid)
                        elif not act.active and to_meta.get("active"):
                            deactivate_slot(page, to_lid, existing_to_sid)
                        if pending_from_delete is not None:
                            _flid, _fsid, _fkey = pending_from_delete
                            if _delete_slot_from_managed_list_ui(page, _flid, _fsid, act.from_list, list_prefix=list_prefix):
                                summary["deleted"] = int(summary.get("deleted", 0)) + 1
                                slot_id_by_key.pop(_fkey, None)
                                slot_meta_by_key.pop(_fkey, None)
                            else:
                                deactivate_slot(page, _flid, _fsid)
                        summary["updated"] = int(summary.get("updated", 0)) + 1
                        applied += 1
                        if store is not None and server:
                            store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=1 if act.active else 0)
                    else:
                        summary["errors"].append(f"move_update:{act.to_list}:{act.x}|{act.y}:ui_returned_false")
                    continue
                if from_still_present:
                    # Source row is still on the old list (in-flight waves or failed delete).
                    # Adding the destination now creates a duplicate that keeps running.
                    if store is not None and server and act.from_list:
                        store.update_target(server, act.village_id, farm_list_name=act.from_list, slot_active=0)
                    summary["skipped_dedupe"] = int(summary.get("skipped_dedupe", 0)) + 1
                    print(
                        f"dead_farm: deferred move {act.from_list}->{act.to_list} "
                        f"{act.x}|{act.y} (source still present; no duplicate add)",
                        flush=True,
                    )
                    continue
                if not act.active:
                    # Never create a duplicate row on a standby/inactive list while another list
                    # (other than the pending source row we are about to replace) already owns coord.
                    _pending_pair = (pending_from_delete[0], str(pending_from_delete[1])) if pending_from_delete is not None else None
                    has_other_live_slot = any(
                        sl.get("x") is not None
                        and sl.get("y") is not None
                        and (int(sl["x"]), int(sl["y"])) == coord
                        and sl.get("list_id") is not None
                        and sl.get("slot_id") is not None
                        and (int(sl["list_id"]), str(sl["slot_id"])) != _pending_pair
                        for sl in (slots or [])
                    )
                    if from_still_present or has_other_live_slot or (_pending_pair is None and coord in existing_coords):
                        if has_other_live_slot and pending_from_delete is not None:
                            _flid, _fsid, _fkey = pending_from_delete
                            if _delete_slot_from_managed_list_ui(page, _flid, _fsid, act.from_list, list_prefix=list_prefix):
                                summary["deleted"] = int(summary.get("deleted", 0)) + 1
                                slot_id_by_key.pop(_fkey, None)
                                slot_meta_by_key.pop(_fkey, None)
                            else:
                                deactivate_slot(page, _flid, _fsid)
                        summary["skipped_dedupe"] = int(summary.get("skipped_dedupe", 0)) + 1
                        if from_still_present:
                            if store is not None and server and act.from_list:
                                store.update_target(server, act.village_id, farm_list_name=act.from_list, slot_active=0)
                            print(
                                f"dead_farm: deferred inactive move {act.from_list}->{act.to_list} "
                                f"{act.x}|{act.y} (kept source inactive; skipped duplicate add)",
                                flush=True,
                            )
                        continue
                ok = _add_slot_to_managed_list_ui(
                    page,
                    to_lid,
                    act.to_list,
                    x=act.x,
                    y=act.y,
                    unit=act.unit,
                    troops=max(1, int(act.troops or 1)),
                    active=act.active,
                    list_prefix=list_prefix,
                )
                if not ok:
                    open_farm_lists(page, fresh=True)
                    ok = _add_slot_to_managed_list_ui(
                        page,
                        to_lid,
                        act.to_list,
                        x=act.x,
                        y=act.y,
                        unit=act.unit,
                        troops=max(1, int(act.troops or 1)),
                        active=act.active,
                        list_prefix=list_prefix,
                    )
                if ok:
                    # Destination add succeeded & verified: now safe to remove source row.
                    if pending_from_delete is not None:
                        _flid, _fsid, _fkey = pending_from_delete
                        if _delete_slot_from_managed_list_ui(page, _flid, _fsid, act.from_list, list_prefix=list_prefix):
                            summary["deleted"] = int(summary.get("deleted", 0)) + 1
                            slot_id_by_key.pop(_fkey, None)
                            slot_meta_by_key.pop(_fkey, None)
                        else:
                            deactivate_slot(page, _flid, _fsid)
                    existing_coords.add(coord)
                    summary["added"] += 1
                    summary["added_coords"].append(coord)
                    applied += 1
                    if store is not None and server:
                        store.update_target(server, act.village_id, farm_list_name=act.to_list, slot_active=1 if act.active else 0)
                else:
                    # Atomic move guarantee: source row was never deleted, so target is not lost.
                    summary["errors"].append(f"move:{act.to_list}:{act.x}|{act.y}:ui_returned_false")
            except Exception as exc:
                summary["errors"].append(f"move:{act.to_list}:{act.x}|{act.y}:{exc}")
        elif act.action == "update_troops" and act.active:
            lid = list_id_by_name.get(act.to_list)
            skey = (act.to_list, act.x, act.y)
            sid = slot_id_by_key.get(skey)
            meta = slot_meta_by_key.get(skey) or {}
            if lid is None or sid is None:
                continue
            try:
                cur_t = int(meta.get("troops") or 0)
                cur_u = meta.get("unit")
                unit_changed = bool(act.unit) and bool(cur_u) and str(cur_u) != str(act.unit)
                if (cur_t != int(act.troops or 0) or unit_changed) and int(act.troops or 0) > 0:
                    # _update_slot_troops_ui already performs at most one fresh reload internally
                    # when menu/edit or DOM verification fails, avoiding double 15-20s reloads.
                    upd_ok = _update_slot_troops_ui(
                        page,
                        lid,
                        sid,
                        act.to_list,
                        x=act.x,
                        y=act.y,
                        unit=act.unit,
                        troops=act.troops,
                        active=act.active,
                        list_prefix=list_prefix,
                    )
                    if upd_ok:
                        summary["updated"] = int(summary.get("updated", 0)) + 1
                        applied += 1
                        # Editing troops never flips the row switch: an inactive row whose plan says
                        # active must still be switched on after its troop count changed.
                        if act.active and not meta.get("active"):
                            if activate_slot(page, lid, sid):
                                summary["activated"] = int(summary.get("activated", 0)) + 1
                                meta["active"] = True
                    else:
                        summary["errors"].append(f"update:{act.to_list}:{act.x}|{act.y}:ui_returned_false")
                        if act.active and not meta.get("active"):
                            if activate_slot(page, lid, sid):
                                summary["activated"] = int(summary.get("activated", 0)) + 1
                                meta["active"] = True
                elif not meta.get("active"):
                    if activate_slot(page, lid, sid):
                        summary["activated"] = int(summary.get("activated", 0)) + 1
                        applied += 1
            except Exception as exc:
                summary["errors"].append(f"update:{act.to_list}:{act.x}|{act.y}:{exc}")

    # Self-healing managed-list dedupe: if a coordinate is active in multiple auto-dead-*
    # lists of this village (e.g., graduated from auto-dead-probe to auto-dead-1-10),
    # deactivate the lower-priority duplicate so each coordinate has at most 1 active slot.
    if not dry_run and page is not None:
        active_by_xy: dict[tuple[int, int], list[tuple[int, str, int, Any]]] = {}
        for (lname, sx, sy), smeta in slot_meta_by_key.items():
            if not smeta.get("active"):
                continue
            lid = list_id_by_name.get(lname)
            sid = slot_id_by_key.get((lname, sx, sy))
            if lid is None or sid is None:
                continue
            low = lname.lower()
            if low == "auto-dead-failed" or low == "auto-dead-pending":
                rank = 0
            elif low == "auto-dead-probe":
                rank = 1
            else:
                rank = 2  # tiered lists (1-10, 10-20, 20+) win over probe
            active_by_xy.setdefault((sx, sy), []).append((rank, lname, lid, sid))
        for (sx, sy), entries in active_by_xy.items():
            if len(entries) <= 1:
                continue
            entries.sort(key=lambda item: (item[0], item[2]), reverse=True)
            for _rank, lname, lid, sid in entries[1:]:
                try:
                    deactivate_slot(page, lid, sid)
                    summary["deactivated"] += 1
                except Exception as exc:
                    summary["errors"].append(f"dedupe_deactivate:{lname}:{sx}|{sy}:{exc}")

    return summary

def to_telegram_message(result: dict, now: float | None = None) -> str:
    """Format a dead_farm automation cycle result for Telegram notifications."""
    if not isinstance(result, dict):
        return "死羊自動化完成。"
    if result.get("skipped"):
        return f"死羊自動化略過：{result.get('reason', '未啟用')}"
    mode = "乾跑" if result.get("dry_run") else "實跑"
    scouts = result.get("scout_dispatches") or []
    scouts_sent = sum(1 for s in scouts if isinstance(s, dict) and s.get("sent"))
    reports = len(result.get("ingested_reports") or [])
    ui = result.get("ui_sync_results") or {}
    added = sum(int(v.get("added", 0)) for v in ui.values() if isinstance(v, dict))
    created = sum(len(v.get("created_lists", [])) for v in ui.values() if isinstance(v, dict))
    return (
        f"死羊自動化（{mode}）完成：新偵測 {result.get('discovered_candidates', 0)} 村、"
        f"全域去重排除 {result.get('excluded_by_dedupe', 0)} 村、"
        f"戰報解析 {reports} 筆、偵察發兵 {scouts_sent}/{len(scouts)} 波、"
        f"羊單新建 {created} 張／新增 {added} 格。"
    )


def collect_farm_list_dedupe_state(
    farm_lists: list[dict],
    slots: list[dict],
    *,
    managed_list_names: set[str] | None = None,
) -> dict[str, Any]:
    """Collect global cross-village, cross-list deduplication coordinates from ALL farm lists.

    Any (x, y) present in ANY farm list of ANY village on the account (oasis, dead, dead-h,
    fat, next target, manual, auto-dead-*, active OR inactive) is captured in
    all_existing_coords. Coordinates in any non-managed list are captured in
    external_existing_coords and must NEVER be scouted or added to any dead-farm list.
    """
    managed = {str(n).strip().lower() for n in (managed_list_names or set()) if str(n).strip()}
    list_meta: dict[Any, dict] = {}
    existing_lists_by_village: dict[int, set[str]] = {}

    for fl in farm_lists or []:
        lid = fl.get("id")
        lname = str(fl.get("name") or "").strip()
        vid_raw = fl.get("village_id")
        vid = int(vid_raw) if vid_raw is not None else None
        if lid is not None:
            list_meta[lid] = {"name": lname, "village_id": vid}
            list_meta[str(lid)] = {"name": lname, "village_id": vid}
        if vid is not None and lname:
            existing_lists_by_village.setdefault(vid, set()).add(lname)

    all_existing_coords: set[tuple[int, int]] = set()
    external_existing_coords: set[tuple[int, int]] = set()
    managed_coords_by_village: dict[int, set[tuple[int, int]]] = {}

    for slot in slots or []:
        sx = slot.get("x")
        sy = slot.get("y")
        if sx is None or sy is None:
            continue
        coord = (int(sx), int(sy))
        all_existing_coords.add(coord)

        lid = slot.get("list_id")
        meta = list_meta.get(lid) or list_meta.get(str(lid)) or {}
        lname = str(slot.get("list_name") or meta.get("name") or "").strip()
        vid_raw = slot.get("village_id") if slot.get("village_id") is not None else meta.get("village_id")
        vid = int(vid_raw) if vid_raw is not None else None

        if lname and lname.lower() in managed:
            if vid is not None:
                managed_coords_by_village.setdefault(vid, set()).add(coord)
        else:
            external_existing_coords.add(coord)

    return {
        "all_existing_coords": all_existing_coords,
        "external_existing_coords": external_existing_coords,
        "existing_lists_by_village": existing_lists_by_village,
        "managed_coords_by_village": managed_coords_by_village,
    }


def load_live_dead_farm_context(
    page,
    config: dict,
    store: DeadFarmStore,
    server: str,
    *,
    managed_list_names: set[str] | None = None,
) -> dict[str, Any]:
    """Read live account farm lists, slots (active & inactive), villages, and home troops."""
    from travian.modules.dead_farm_planner import parse_raid_village_specs, village_matches_selector
    from travian.modules.farm_list import fill_missing_rows, list_farm_lists, open_farm_lists
    from travian.modules.patrol import _home_troops, learn_village, read_player, red_sword_slots

    open_farm_lists(page, fresh=True)
    farm_lists = list_farm_lists(page)
    slots = red_sword_slots(page)
    slots = fill_missing_rows(page, farm_lists, slots)
    dedupe = collect_farm_list_dedupe_state(farm_lists, slots, managed_list_names=managed_list_names)

    player = read_player(page) or {}
    saved_villages = (
        config.get("automations", {})
        .get("farm_list", {})
        .get("patrol", {})
        .get("villages", {})
    ) or {}
    merged_meta: dict[int, dict[str, Any]] = {}
    for raw_vid, info in saved_villages.items():
        try:
            vid = int(raw_vid)
        except (TypeError, ValueError):
            continue
        if isinstance(info, dict):
            merged_meta[vid] = {"name": str(info.get("name") or ""), "tribe": info.get("tribe")}
    for raw_vid, info in (player.get("villages") or {}).items():
        try:
            vid = int(raw_vid)
        except (TypeError, ValueError):
            continue
        cur = merged_meta.setdefault(vid, {"name": "", "tribe": None})
        if info.get("name"):
            cur["name"] = str(info["name"])
        if info.get("tribe") is not None:
            cur["tribe"] = info["tribe"]

    map_rows = store.latest_villages_by_ids(server, list(merged_meta.keys()))
    own_player_ids = {
        int(r["player_id"])
        for r in map_rows.values()
        if r.get("player_id") is not None
    }
    own_total_pop = sum(int(r.get("population") or 0) for r in map_rows.values())
    if own_player_ids:
        try:
            snap_dates = store.snapshot_dates(server)
            if snap_dates:
                with store._connect() as _conn:
                    _ph = ",".join("?" for _ in own_player_ids)
                    _row = _conn.execute(
                        f"SELECT SUM(population) FROM village_snapshots WHERE server = ? AND snapshot_date = ? AND player_id IN ({_ph})",
                        (server, snap_dates[-1], *sorted(own_player_ids)),
                    ).fetchone()
                    if _row and _row[0]:
                        own_total_pop = max(own_total_pop, int(_row[0]))
        except Exception:
            pass
    own_total_pop = max(100, own_total_pop)

    # Build initial VillageSupply stubs so we can resolve which villages actually need troop reads
    stub_villages: list[VillageSupply] = []
    for vid, meta in sorted(merged_meta.items()):
        mrow = map_rows.get(vid)
        if not mrow:
            continue
        tribe = meta.get("tribe") or mrow.get("tribe_id") or player.get("account") or 1
        stub_villages.append(
            VillageSupply(
                village_id=vid,
                name=meta.get("name") or str(mrow.get("village_name") or vid),
                x=int(mrow["x"]),
                y=int(mrow["y"]),
                tribe=int(tribe),
                available_troops={},
                population=own_total_pop,
            )
        )

    raid_cfg = str(get_param(config, "dead_farm.raid_villages") or "")
    scout_cfg = str(get_param(config, "dead_farm.scout_villages") or "")
    needed_tokens: list[str] = []
    for r_tok, s_tok in parse_raid_village_specs(raid_cfg):
        needed_tokens.append(r_tok)
        if s_tok:
            needed_tokens.append(s_tok)
    needed_tokens.extend(parse_csv_tokens(scout_cfg))
    cata_cfg = str(get_param(config, "dead_farm.catapult_villages") or "")
    needed_tokens.extend(parse_csv_tokens(cata_cfg))

    # Single unified troop snapshot: statistics totals + rally-point filter=3 own troops home.
    from travian.modules.troop_snapshot import fetch_troop_snapshot
    from travian.modules.farm_rules import load_disabled_village_tokens, village_is_disabled
    from travian.modules import troop_ledger as _troop_ledger
    _disabled_tokens = load_disabled_village_tokens()
    with _troop_ledger.connect() as _lc:
        _known_sources = {int(r[0]) for r in _lc.execute("SELECT DISTINCT village_id FROM farm_list_sources")}
    _rally_ids = [
        int(v.village_id) for v in stub_villages
        if not village_is_disabled(v.village_id, v.name, _disabled_tokens)
        and (not _known_sources or int(v.village_id) in _known_sources)
    ]
    troop_snap = fetch_troop_snapshot(page, rally_villages=_rally_ids)

    villages_out: list[VillageSupply] = []
    for stub in stub_villages:
        troops: dict[str, int] = troop_snap.home_for(stub.village_id)
        roster: dict[str, int] = troop_snap.total_for(stub.village_id)
        snap_tribe = troop_snap.tribe_for(stub.village_id)
        tribe = int(snap_tribe) if snap_tribe is not None else stub.tribe
        # Never fall back to estimating owned totals from instantaneous home troops when statistics page read failed.
        if not roster and (not needed_tokens or village_matches_selector(stub, needed_tokens)):
            print(
                f"dead_farm: troop_snapshot missing total for {stub.name} ({stub.village_id}); skipping roster fallback",
                flush=True,
            )
        villages_out.append(
            VillageSupply(
                village_id=stub.village_id,
                name=stub.name,
                x=stub.x,
                y=stub.y,
                tribe=tribe,
                available_troops=troops,
                roster_troops={u: c for u, c in roster.items() if int(c or 0) > 0},
                population=stub.population,
            )
        )

    return {
        "villages": villages_out,
        "own_player_ids": own_player_ids,
        "own_village_ids": set(merged_meta.keys()),
        "farm_lists": farm_lists,
        "slots": slots,
        "troop_snapshot": troop_snap,
        **dedupe,
    }


ROSTER_PATH = Path("data/dead_farm_roster.json")


def _load_roster_memory() -> dict[str, dict[str, int]]:
    import json

    try:
        data = json.loads(ROSTER_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _update_roster_memory(memory: dict, village_id: int, totals: dict[str, int]) -> dict[str, int]:
    """Remember the largest total count ever seen per unit (home + away troops)."""
    key = str(int(village_id))
    cur = {str(u): int(c or 0) for u, c in (memory.get(key) or {}).items()}
    for u, c in (totals or {}).items():
        cur[str(u)] = max(int(cur.get(str(u), 0) or 0), int(c or 0))
    memory[key] = cur
    return cur


def _save_roster_memory(memory: dict) -> None:
    import json

    try:
        ROSTER_PATH.parent.mkdir(parents=True, exist_ok=True)
        ROSTER_PATH.write_text(json.dumps(memory, indent=2, sort_keys=True) + "\n")
    except Exception as exc:
        print(f"dead_farm: roster memory save failed: {exc}", flush=True)


def _read_village_total_troops(page) -> dict[str, int]:
    """Total troops the village owns (dorf1 #troops includes troops away on raids)."""
    try:
        rows = page.evaluate(
            """() => {
                const out = {};
                for (const tr of document.querySelectorAll('#troops tr')) {
                    const img = tr.querySelector('img.unit');
                    const num = tr.querySelector('td.num');
                    if (!img || !num) continue;
                    const m = (img.className || '').match(/u(\\d+)/);
                    if (!m) continue;
                    const u = parseInt(m[1], 10);
                    if (u < 1 || u > 70) continue;
                    const idx = ((u - 1) % 10) + 1;
                    out['t' + idx] = parseInt((num.innerText || '0').replace(/\\D/g, ''), 10) || 0;
                }
                return out;
            }"""
        )
        return {str(k): int(v or 0) for k, v in (rows or {}).items()}
    except Exception:
        return {}


_LIVE_SYNC_SEEN: dict[tuple[str, int], tuple[int, int]] = {}


def _managed_list_rank(lname: str, pending_list_name: str, failed_list_name: str) -> int:
    low = str(lname or "").strip().lower()
    if low == pending_list_name.lower():
        return 0
    if low == "auto-dead-probe":
        return 1
    if low == failed_list_name.lower():
        return 2
    return 3


def _prefer_live_managed_slot(
    prev_slot: dict[str, Any] | None,
    cand_slot: dict[str, Any],
    pending_list_name: str,
    failed_list_name: str,
) -> dict[str, Any]:
    """Pick which live managed copy of one target represents it.

    An active copy always beats an inactive one (an inactive copy in auto-dead-probe/failed
    must not hide the active auto-dead-1-10 row); ties go to the higher managed-list rank.
    """
    if prev_slot is None:
        return cand_slot
    prev_key = (
        1 if prev_slot.get('active') else 0,
        _managed_list_rank(str(prev_slot.get('list_name') or ''), pending_list_name, failed_list_name),
    )
    cand_key = (
        1 if cand_slot.get('active') else 0,
        _managed_list_rank(str(cand_slot.get('list_name') or ''), pending_list_name, failed_list_name),
    )
    return cand_slot if cand_key >= prev_key else prev_slot


def _sync_live_slot_state(db, server, tvid, lname, active, pending_list_name, failed_list_name) -> None:
    key = (str(server), int(tvid))
    score = (1 if active else 0, _managed_list_rank(lname, pending_list_name, failed_list_name))
    prev = _LIVE_SYNC_SEEN.get(key)
    if prev is not None and prev > score:
        return
    _LIVE_SYNC_SEEN[key] = score
    db.update_target(server, tvid, farm_list_name=lname, slot_active=1 if active else 0)


def _dedupe_active_managed_slots(
    page,
    slots: list[dict],
    farm_lists: list[dict],
    *,
    canonical_owner: dict[tuple[int, int], int],
    pending_list_name: str,
    failed_list_name: str,
) -> list[tuple[int, str, int, int]]:
    """Deactivate duplicate ACTIVE bot-managed auto-dead-* rows for the same coordinate.

    Uses a fresh post-sync read, so duplicates created by this cycle's own promotions/moves
    (probe -> tier on the same village, or a row moved to another village) are visible. The
    per-village self-heal inside apply_tiered_sync_plan only sees the pre-sync snapshot, and the
    planner keeps one slot per target, so such duplicates were otherwise left active.
    Keeps the canonical owner village when known, then the higher list rank (tier > probe).
    Returns the deactivated (village_id, list_name, x, y).
    """
    from travian.modules.farm_list import deactivate_slot

    names = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in farm_lists if fl.get("id") is not None}
    vids = {
        int(fl["id"]): int(fl["village_id"])
        for fl in farm_lists
        if fl.get("id") is not None and fl.get("village_id") is not None
    }
    waiting = {pending_list_name.lower(), failed_list_name.lower()}
    by_xy: dict[tuple[int, int], list[tuple[tuple[int, int], int, str, int, Any]]] = {}
    for sl in slots or []:
        if sl.get("x") is None or sl.get("y") is None or sl.get("list_id") is None or not sl.get("active"):
            continue
        lid = int(sl["list_id"])
        lname = str(sl.get("list_name") or names.get(lid, "")).strip()
        if not is_managed_dead_farm_list(lname) or lname.lower() in waiting:
            continue
        sid = sl.get("slot_id")
        svid = sl.get("village_id") if sl.get("village_id") is not None else vids.get(lid)
        if sid is None or svid is None:
            continue
        xy = (int(sl["x"]), int(sl["y"]))
        owner = canonical_owner.get(xy)
        rank = _managed_list_rank(lname, pending_list_name, failed_list_name)
        key = (1 if owner is not None and int(owner) == int(svid) else 0, rank)
        by_xy.setdefault(xy, []).append((key, int(svid), lname, lid, sid))
    from travian.modules.farm_list import open_farm_lists as _dedupe_open_lists

    done: list[tuple[int, str, int, int]] = []
    opened_fl = False
    for (x, y), entries in by_xy.items():
        if len(entries) <= 1:
            continue
        if not opened_fl and page is not None:
            try:
                _dedupe_open_lists(page, fresh=True)
            except Exception:
                pass
            opened_fl = True
        entries.sort(key=lambda e: e[0], reverse=True)
        for _key, svid, lname, lid, sid in entries[1:]:
            try:
                ok = deactivate_slot(page, lid, sid)
                if not ok and page is not None:
                    _dedupe_open_lists(page, fresh=True)
                    ok = deactivate_slot(page, lid, sid)
                if ok:
                    done.append((svid, lname, x, y))
            except Exception as exc:
                print(f"dead_farm: post-sync dedupe failed {lname} {x}|{y}: {type(exc).__name__}", flush=True)
    return done


def _finder_role(fn):
    import functools
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        from travian.modules.farm_manager import role
        with role("finder"):
            return fn(*args, **kwargs)
    wrapped.__name__ = fn.__name__
    wrapped.__doc__ = fn.__doc__
    return wrapped


@_finder_role
def run_dead_farm_cycle(
    page,
    config: dict,
    *,
    villages: list[VillageSupply] = (),
    store: DeadFarmStore | None = None,
    server: str = SERVER,
    now: float | None = None,
    dry_run: bool | None = None,
    sync_map_sql: bool = True,
    existing_lists_by_village: dict[int, set[str]] | None = None,
    existing_slots_by_village: dict[int, dict[int, dict]] | None = None,
    global_existing_coords: set[tuple[int, int]] | None = None,
    managed_coords_by_village: dict[int, set[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    """Execute one guarded dead-farm discovery, scouting, probing, and tier-sync cycle."""
    ts = time.time() if now is None else float(now)
    effective_dry_run = bool(get_param(config, "dead_farm.dry_run")) if dry_run is None else bool(dry_run)

    if not is_enabled(config):
        return {
            "skipped": True,
            "reason": "dead_farm.enabled is False",
            "dry_run": effective_dry_run,
        }

    db = store or DeadFarmStore(DEFAULT_DB_PATH)
    map_synced = False
    if sync_map_sql:
        from travian.modules.map_schedule import MapSyncScheduler

        map_result = MapSyncScheduler(db, server).sync(ts)
        map_synced = map_result["status"] == "updated"
        if map_result["status"] != "skipped":
            print(f"dead_farm: map.sql sync {map_result}", flush=True)

    map_radius = int(get_param(config, "dead_farm.map_radius"))
    inactive_days = int(get_param(config, "dead_farm.inactive_days"))
    max_distance = float(get_param(config, "dead_farm.max_distance"))
    min_pop = int(get_param(config, "dead_farm.min_population"))
    max_pop = int(get_param(config, "dead_farm.max_population"))
    raw_df_params = (config.get("params") or {}).get("dead_farm") or {}
    _policy_raid_denied = [
        str(k).strip()
        for k, v in (raw_df_params.get("alliance_policies") or {}).items()
        if isinstance(v, dict) and v.get("raid") is False and str(k).strip()
    ]
    excl_alliances = list(dict.fromkeys(
        parse_csv_tokens(get_param(config, "dead_farm.excluded_alliances"))
        + parse_csv_tokens(raw_df_params.get("exclude_alliances"))
        + _policy_raid_denied
    ))
    excl_players = list(dict.fromkeys(
        parse_csv_tokens(get_param(config, "dead_farm.excluded_players"))
        + parse_csv_tokens(raw_df_params.get("exclude_players"))
    ))
    max_probe_wave = int(get_param(config, "dead_farm.max_probe_wave_troops"))
    max_wave = int(get_param(config, "dead_farm.max_wave_troops"))
    raid_villages_cfg = str(get_param(config, "dead_farm.raid_villages") or "")
    scout_villages_cfg = str(get_param(config, "dead_farm.scout_villages") or "")
    probe_list_name = str(get_param(config, "dead_farm.probe_list_name"))
    probe_min_raids = int(get_param(config, "dead_farm.probe_min_raids"))
    pending_list_name = str(get_param(config, "dead_farm.pending_list_name"))
    failed_list_name = str(get_param(config, "dead_farm.failed_list_name"))
    min_eff = float(get_param(config, "dead_farm.min_efficiency_ratio"))
    buckets = str(get_param(config, "dead_farm.efficiency_buckets"))
    haul_window = float(get_param(config, "dead_farm.haul_window_hours"))

    managed_names = {
        pending_list_name,
        probe_list_name,
        failed_list_name,
        *efficiency_bucket_names(buckets),
    }

    villages_list = list(villages)
    own_player_ids: set[int] = set()
    own_village_ids: set[int] = {v.village_id for v in villages_list}
    external_coords: set[tuple[int, int]] = set(global_existing_coords or set())
    all_existing_coords: set[tuple[int, int]] = set(global_existing_coords or set())
    managed_by_vid: dict[int, set[tuple[int, int]]] = dict(managed_coords_by_village or {})
    lists_by_vid: dict[int, set[str]] = dict(existing_lists_by_village or {})
    live_farm_lists: list[dict] | None = None
    live_slots: list[dict] | None = None

    if page is not None and not villages_list and global_existing_coords is None:
        live = load_live_dead_farm_context(
            page, config, db, server, managed_list_names=managed_names
        )
        villages_list = live["villages"]
        own_player_ids = set(live["own_player_ids"])
        own_village_ids = set(live["own_village_ids"])
        external_coords = set(live["external_existing_coords"])
        all_existing_coords = set(live["all_existing_coords"])
        managed_by_vid = dict(live["managed_coords_by_village"])
        lists_by_vid = dict(live["existing_lists_by_village"])
        live_farm_lists = live.get("farm_lists")
        live_slots = live.get("slots")

    # 0a. Own alliance can never be raided/scouted ("自己盟不能搶").
    # Resolve our player + alliance from the latest map.sql snapshot using our own villages,
    # refresh owner/alliance of every stored target (owners may have joined our alliance later),
    # and add our alliance id/tag + own player ids to the exclusion lists used by discovery,
    # scouting, planning, the 1h fast-track and the live UI sync (which deactivates excluded slots).
    own_alliance_info: dict[str, Any] = {"player_ids": set(), "alliance_ids": set(), "alliance_names": set()}
    try:
        db.refresh_target_owners_from_latest(server)
        own_alliance_info = db.own_alliance(
            server,
            own_village_ids=set(own_village_ids) | {v.village_id for v in villages_list},
            own_player_ids=own_player_ids,
        )
    except Exception as exc:
        print(f"dead_farm: own-alliance lookup failed: {type(exc).__name__}", flush=True)
    own_player_ids |= {int(x) for x in own_alliance_info.get("player_ids") or set()}
    own_alliance_ids = {int(x) for x in own_alliance_info.get("alliance_ids") or set()}
    own_alliance_names = {str(x) for x in own_alliance_info.get("alliance_names") or set()}
    excl_alliances = list(dict.fromkeys(
        list(excl_alliances)
        + sorted(str(a) for a in own_alliance_ids)
        + sorted(own_alliance_names)
    ))
    excl_players = list(dict.fromkeys(list(excl_players) + sorted(str(p) for p in own_player_ids)))
    if own_alliance_ids or own_alliance_names:
        print(
            f"dead_farm: own alliance excluded aid={sorted(own_alliance_ids)} "
            f"tag={sorted(own_alliance_names)} own_players={sorted(own_player_ids)}",
            flush=True,
        )

    # Scouting and battle reports are collected independently by the periodic report_collector job.
    ingested_reports: list[dict[str, Any]] = []

    # 0a-cata. Ingest catapult reports (and expire past-ETA missions) before observation
    # decisions run so completed demolitions (e.g. 36|78, 108|112) update wall/residence
    # and trigger observation restart in the same cycle instead of lagging one full round.
    _pre_cata_reports: list[dict[str, Any]] = []
    _pre_cata_ingested = False
    try:
        if bool(get_param(config, "dead_farm.catapult_enabled")):
            if page is not None and not effective_dry_run:
                from travian.modules.dead_farm_catapult import (
                    fetch_and_ingest_catapult_reports as _pre_fetch_cata,
                )

                _pre_cata_reports = _pre_fetch_cata(
                    page, db, server, own_player_ids=own_player_ids, now=ts
                )
                _pre_cata_ingested = True
            db.expire_past_eta_catapult_missions(server, now=ts)
    except Exception as _pre_cata_exc:
        print(
            f"dead_farm: early catapult report ingest skipped {type(_pre_cata_exc).__name__}: {_pre_cata_exc}",
            flush=True,
        )

    # 0b. Record player-wide troop lockouts from the freshly ingested scout reports BEFORE any
    # scout is planned, so villages of a player that just showed troops are never scouted again
    # in this same cycle (the UI pause itself still runs later in step 3d/4c).
    try:
        from travian.modules.dead_farm_player_pause import (
            collect_troop_triggers as _pre_collect,
            load_owner_index as _pre_owners,
            record_trigger_incidents as _pre_record,
        )

        _pre_record(
            db,
            server,
            _pre_collect(db, server, _pre_owners(db, server)),
            own_player_ids=own_player_ids,
            now=ts,
        )
    except Exception as _pre_exc:
        print(f"dead_farm: player_pause pre-scout record skipped {type(_pre_exc).__name__}: {_pre_exc}", flush=True)

    # 1. Discover dead-farm candidates around supplied villages (or origin 0|0)
    discovered = 0
    excluded_by_dedupe = 0
    origins = [(v.x, v.y) for v in villages_list] or [(0, 0)]
    seen_vids: set[int] = set()
    _bs_checkpoint('dead_farm:For')
    for ox, oy in origins:
        cands = db.detect_dead_farms(
            server,
            origin=(ox, oy),
            inactive_days=inactive_days,
            max_distance=max_distance,
            min_population=min_pop,
            max_population=max_pop,
            excluded_alliance_names=excl_alliances,
            excluded_player_names=excl_players,
            excluded_alliance_ids=own_alliance_ids,
            own_player_ids=own_player_ids,
            map_radius=map_radius,
        )
        for cand in cands:
            if cand.village_id in seen_vids:
                continue
            seen_vids.add(cand.village_id)
            if cand.village_id in own_village_ids or (
                cand.player_id is not None and int(cand.player_id) in own_player_ids
            ):
                continue
            if (int(cand.x), int(cand.y)) in all_existing_coords:
                excluded_by_dedupe += 1
                continue
            db.upsert_candidate(server, cand, pending_list_name=pending_list_name, now=ts)
            discovered += 1

    # 2. Plan & optionally dispatch scouts ONLY from configured scout villages
    _scout_locked_pids: set[int] = set()
    _scout_locked_xy: set[tuple[int, int]] = set()
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.dead_farm_player_pause import (
            active_player_locks as _scout_locks,
            load_owner_index as _scout_owners,
            locked_player_coords as _scout_locked_coords,
        )

        _scout_locked_pids = {int(p) for p in _scout_locks(db, server)} - {int(p) for p in own_player_ids}
        if _scout_locked_pids:
            _scout_locked_xy = _scout_locked_coords(db, server, _scout_owners(db, server))
    except Exception as _sl_exc:
        print(f"dead_farm: scout locked-player lookup skipped {type(_sl_exc).__name__}: {_sl_exc}", flush=True)
    # Enroll red/yellow sword targets in existing manual non-oasis lists into dead_farm_targets
    # so they enter the defense-scout -> catapult -> reopen pipeline instead of staying disabled forever.
    manual_sword_coords: set[tuple[int, int]] = set()
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.dead_farm_map import DeadFarmCandidate as _ManualCand
        from travian.modules.dead_farm_planner import is_target_excluded as _manual_is_excl
        from travian.modules.dead_farm_scout import STATE_SCOUT_DEF_QUEUED as _STATE_DEF_Q
        from travian.modules.manual_farm_optimizer import (
            _parse_slot_raid_unix as _m_raid_unix,
            _slot_icon_code as _m_icon_code,
            is_optimizable_manual_list as _m_is_opt,
        )

        _ms_rows_by_lid: dict[int, list[dict]] = {}
        for _sl in (live_slots or []):
            if _sl.get("list_id") is not None:
                _ms_rows_by_lid.setdefault(int(_sl["list_id"]), []).append(_sl)
        _ms_snaps: dict[tuple[int, int], dict[str, Any]] = {}
        with db._connect() as _ms_conn:
            _ms_ld = _ms_conn.execute(
                "SELECT MAX(snapshot_date) FROM village_snapshots WHERE server = ?",
                (server,),
            ).fetchone()[0]
            if _ms_ld:
                for _sr in _ms_conn.execute(
                    "SELECT village_id, x, y, tribe_id, village_name, player_id, player_name, "
                    "alliance_id, alliance_name, population "
                    "FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                    (server, _ms_ld),
                ):
                    _ms_snaps[(int(_sr["x"]), int(_sr["y"]))] = dict(_sr)
        _overlay_report_owners(db, server, _ms_snaps)

        _ms_enrolled = 0
        for _fl in (live_farm_lists or []):
            if _fl.get("id") is None:
                continue
            _lid = int(_fl["id"])
            _lrows = _ms_rows_by_lid.get(_lid, [])
            if not _m_is_opt(_fl, _lrows):
                continue
            _lname = str(_fl.get("name") or "").strip()
            for _sl in _lrows:
                if _sl.get("x") is None or _sl.get("y") is None:
                    continue
                if _m_icon_code(_sl) not in ("2", "3"):
                    continue
                _xy = (int(_sl["x"]), int(_sl["y"]))
                _snap = _ms_snaps.get(_xy)
                if not _snap:
                    continue
                _aid = _snap.get("alliance_id")
                _pid = _snap.get("player_id")
                _aname = str(_snap.get("alliance_name") or "").strip().upper()
                if (
                    (_aid is not None and int(_aid) in own_alliance_ids)
                    or (_pid is not None and int(_pid) in own_player_ids)
                    or _aname == "ASI"
                ):
                    continue
                if (_pid is not None and int(_pid) in _scout_locked_pids) or _xy in _scout_locked_xy:
                    continue
                if _manual_is_excl(_snap, excl_alliances, excl_players):
                    continue
                _tvid = int(_snap["village_id"])
                manual_sword_coords.add(_xy)
                _existing = db.get_target(server, _tvid)
                _slot_raid_at = _m_raid_unix(_sl)
                if _existing is None:
                    _cand = _ManualCand(
                        village_id=_tvid,
                        x=_xy[0],
                        y=_xy[1],
                        tribe_id=int(_snap.get("tribe_id") or 1),
                        village_name=str(_snap.get("village_name") or ""),
                        player_id=int(_pid) if _pid is not None else None,
                        player_name=str(_snap.get("player_name") or ""),
                        alliance_id=int(_aid) if _aid is not None else None,
                        alliance_name=str(_snap.get("alliance_name") or ""),
                        population=int(_snap.get("population") or 0),
                        inactive_days=inactive_days,
                        distance=float(_sl.get("distance") or 0.0),
                    )
                    db.upsert_candidate(server, _cand, pending_list_name=f"manual:{_lname}", now=ts)
                    db.update_target(
                        server,
                        _tvid,
                        state=_STATE_DEF_Q,
                        fail_reason="",
                        next_scout_after=None,
                        updated_at=ts,
                    )
                    _ms_enrolled += 1
                else:
                    # Re-queue defense scout if never defense-scouted or scout is older than the red/yellow raid
                    _last_sc = float(_existing.get("last_scout_at") or 0.0)
                    _pending_until = _existing.get("next_scout_after")
                    _in_flight = _pending_until is not None and ts < float(_pending_until)
                    _needs_rescout = (
                        _existing.get("wall_level") is None
                        or (_slot_raid_at > 0.0 and _last_sc < _slot_raid_at)
                    )
                    if (
                        _needs_rescout
                        and not _in_flight
                        and _existing.get("has_defenders") != 1
                        and str(_existing.get("state") or "") != _STATE_DEF_Q
                    ):
                        db.update_target(
                            server,
                            _tvid,
                            state=_STATE_DEF_Q,
                            fail_reason="",
                            next_scout_after=None,
                            updated_at=ts,
                        )
                        _ms_enrolled += 1
        if _ms_enrolled:
            print(
                f"dead_farm: enrolled {_ms_enrolled} manual red/yellow sword targets for defense scout/catapult "
                f"(total_manual_sword={len(manual_sword_coords)})",
                flush=True,
            )
    except Exception as _ms_exc:
        print(f"dead_farm: manual sword enrollment skipped {type(_ms_exc).__name__}: {_ms_exc}", flush=True)

    _bs_checkpoint('dead_farm:Peter 2026-12-29 88-74 kemerova capital has no defense scout')
    # Peter 2026-12-29: 88|-74 (kemerova capital) has no defense scout. Queue one so wall/palace
    # can be checked before any demolition. Do not treat this as a raid allocation.
    try:
        from travian.modules.dead_farm_scout import STATE_SCOUT_DEF_QUEUED as _KEM_DEF_Q
        from travian.modules.dead_farm_map import DeadFarmCandidate as _ManualCand
        _kem = db.get_target(server, 7341)
        _kem_scouted = False
        if _kem is not None and any(_kem.get(k) is not None for k in ("wall_level", "residence_level", "palace_level")):
            _kem_scouted = True
        if not _kem_scouted:
            if _kem is None:
                _snap_k = None
                with db._connect() as _kc:
                    _snap_k = _kc.execute(
                        "SELECT village_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population "
                        "FROM village_snapshots WHERE village_id = 7341 ORDER BY snapshot_date DESC LIMIT 1"
                    ).fetchone()
                if _snap_k is not None:
                    _cand_k = _ManualCand(
                        village_id=7341,
                        x=int(_snap_k["x"]),
                        y=int(_snap_k["y"]),
                        tribe_id=int(_snap_k["tribe_id"] or 1),
                        village_name=str(_snap_k["village_name"] or ""),
                        player_id=int(_snap_k["player_id"]) if _snap_k["player_id"] is not None else None,
                        player_name=str(_snap_k["player_name"] or ""),
                        alliance_id=int(_snap_k["alliance_id"]) if _snap_k["alliance_id"] is not None else None,
                        alliance_name=str(_snap_k["alliance_name"] or ""),
                        population=int(_snap_k["population"] or 0),
                        inactive_days=0,
                        distance=0.0,
                    )
                    db.upsert_candidate(server, _cand_k, pending_list_name="manual:dead", now=ts)
            db.update_target(
                server,
                7341,
                state=_KEM_DEF_Q,
                fail_reason="",
                next_scout_after=None,
                updated_at=ts,
            )
            print("dead_farm: queued defense scout for 88|-74 (kemerova capital)", flush=True)
    except Exception as _kem_exc:
        print(f"dead_farm: 88|-74 defense scout queue skipped {type(_kem_exc).__name__}: {_kem_exc}", flush=True)

    # Peter 2026-12-23: observation lists are scouted periodically (defense + resources) through the
    # same scout queue; the decision after the reports is made here too. Observation rows are still
    # never raided by the observation list.
    observation_coords: set[tuple[int, int]] = set()
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.observation_scout import run_observation_scouts
        _obs = run_observation_scouts(
            db, server, live_farm_lists or [], live_slots or [], now=ts,
            own_alliance_ids=own_alliance_ids, own_player_ids=own_player_ids,
            locked_player_ids=_scout_locked_pids,
        )
        observation_coords = set(_obs.get("coords") or set())
        if True:
            print(
                f"dead_farm: observation scout enrolled={_obs.get('enrolled')} queued={_obs.get('queued')} "
                f"decisions={_obs.get('decisions')} skipped={_obs.get('skipped', [])[:6]} "
                f"observation_targets={len(observation_coords)}",
                flush=True,
            )
        _obs_urgent = {
            k: v for k, v in (_obs.get("decisions") or {}).items()
            if isinstance(v, str) and v.startswith(("leave:cranny=", "restart:"))
        }
        if _obs_urgent and page is not None and not effective_dry_run and live_farm_lists and live_slots:
            try:
                from travian.modules.farm_disposition import run_disposition as _obs_run_disp
                from travian.modules.farm_rules import classify_list as _obs_classify_list
                _obs_by_lid: dict[str, list[dict]] = {}
                for _osl in live_slots:
                    if _osl.get("list_id") is not None:
                        _obs_by_lid.setdefault(str(_osl["list_id"]), []).append(_osl)
                _obs_kinds = {lid: _obs_classify_list(rows)[0] for lid, rows in _obs_by_lid.items()}
                _obs_rules = (((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {})
                _obs_disp = _obs_run_disp(
                    page, live_slots, live_farm_lists, _obs_kinds, _obs_rules,
                    now=time.time(), min_interval=0.0,
                )
                print(
                    f"dead_farm: observation immediate disposition trigger={_obs_urgent} "
                    f"moved={_obs_disp.get('moved')} deleted={_obs_disp.get('deleted')} "
                    f"errors={_obs_disp.get('errors', [])[:4]}",
                    flush=True,
                )
                if _obs_disp.get("moved") or _obs_disp.get("deleted") or _obs_disp.get("deactivated"):
                    _post_obs = load_live_dead_farm_context(
                        page, config, db, server, managed_list_names=managed_names
                    )
                    live_farm_lists = _post_obs.get("farm_lists") or live_farm_lists
                    live_slots = _post_obs.get("slots") or live_slots
                    _post_obs_lids = {
                        int(fl["id"]) for fl in (live_farm_lists or [])
                        if fl.get("id") is not None and str(fl.get("name") or "").strip() == "觀察"
                    }
                    observation_coords = {
                        (int(sl["x"]), int(sl["y"])) for sl in (live_slots or [])
                        if sl.get("list_id") is not None and int(sl["list_id"]) in _post_obs_lids
                        and sl.get("x") is not None and sl.get("y") is not None
                    }
            except Exception as _obs_disp_exc:
                print(
                    f"dead_farm: observation immediate disposition failed {type(_obs_disp_exc).__name__}: {_obs_disp_exc}",
                    flush=True,
                )
    except Exception as _obs_exc:
        print(f"dead_farm: observation scout skipped {type(_obs_exc).__name__}: {_obs_exc}", flush=True)

    # Waiting-list rows (auto-dead-waiting) must also be scouted so queued rows never stall forever.
    # Rows moved into auto-dead-waiting by farm_disposition without a dead_farm_targets record are
    # enrolled when they are unlocked, non-ASI, non-excluded, and not actively growing population.
    waiting_coords: set[tuple[int, int]] = set()
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.dead_farm_map import DeadFarmCandidate as _WaitCand
        from travian.modules.dead_farm_planner import is_target_excluded as _wait_is_excl
        from travian.modules.dead_farm_scout import STATE_SCOUT_DEF_QUEUED as _WAIT_DEF_Q

        _wait_names = {str(pending_list_name or "").strip().lower(), "auto-dead-waiting"}
        _wait_lids = {
            int(fl["id"])
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None and str(fl.get("name") or "").strip().lower() in _wait_names
        }
        _wait_rows = [
            sl for sl in (live_slots or [])
            if sl.get("list_id") is not None
            and int(sl["list_id"]) in _wait_lids
            and sl.get("x") is not None
            and sl.get("y") is not None
        ]
        if _wait_rows:
            _wait_snaps: dict[tuple[int, int], dict[str, Any]] = {}
            _wait_growing: set[tuple[int, int]] = set()
            with db._connect() as _wconn:
                _w_dates = [
                    r[0] for r in _wconn.execute(
                        "SELECT DISTINCT snapshot_date FROM village_snapshots WHERE server = ? "
                        "ORDER BY snapshot_date DESC LIMIT 5",
                        (server,),
                    ).fetchall()
                ]
                if _w_dates:
                    _w_ld = _w_dates[0]
                    for _sr in _wconn.execute(
                        "SELECT village_id, x, y, tribe_id, village_name, player_id, player_name, "
                        "alliance_id, alliance_name, population "
                        "FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                        (server, _w_ld),
                    ):
                        _wait_snaps[(int(_sr["x"]), int(_sr["y"]))] = dict(_sr)
                    _w_xy_list = sorted({(int(sl["x"]), int(sl["y"])) for sl in _wait_rows})
                    for _wx, _wy in _w_xy_list:
                        _pvals = [
                            int(r[0] or 0) for r in _wconn.execute(
                                "SELECT population FROM village_snapshots "
                                "WHERE server = ? AND x = ? AND y = ? "
                                "ORDER BY snapshot_date DESC LIMIT 3",
                                (server, _wx, _wy),
                            ).fetchall()
                        ]
                        if len(_pvals) >= 2 and _pvals[0] > _pvals[-1]:
                            _wait_growing.add((_wx, _wy))
            _w_enrolled: list[str] = []
            _w_skipped_growing: list[str] = []
            for _sl in _wait_rows:
                _xy = (int(_sl["x"]), int(_sl["y"]))
                _snap = _wait_snaps.get(_xy)
                if not _snap:
                    continue
                _aid = _snap.get("alliance_id")
                _pid = _snap.get("player_id")
                _aname = str(_snap.get("alliance_name") or "").strip().upper()
                if (
                    (_aid is not None and int(_aid) in own_alliance_ids)
                    or (_pid is not None and int(_pid) in own_player_ids)
                    or _aname == "ASI"
                ):
                    continue
                if (_pid is not None and int(_pid) in _scout_locked_pids) or _xy in _scout_locked_xy:
                    continue
                if _wait_is_excl(_snap, excl_alliances, excl_players):
                    continue
                _tvid = int(_snap["village_id"])
                _existing = db.get_target(server, _tvid)
                if _existing is None:
                    if _xy in _wait_growing:
                        _w_skipped_growing.append(f"{_xy[0]}|{_xy[1]}")
                        continue
                    _cand = _WaitCand(
                        village_id=_tvid,
                        x=_xy[0],
                        y=_xy[1],
                        tribe_id=int(_snap.get("tribe_id") or 1),
                        village_name=str(_snap.get("village_name") or ""),
                        player_id=int(_pid) if _pid is not None else None,
                        player_name=str(_snap.get("player_name") or ""),
                        alliance_id=int(_aid) if _aid is not None else None,
                        alliance_name=str(_snap.get("alliance_name") or ""),
                        population=int(_snap.get("population") or 0),
                        inactive_days=inactive_days,
                        distance=float(_sl.get("distance") or 0.0),
                    )
                    db.upsert_candidate(server, _cand, pending_list_name=pending_list_name, now=ts)
                    db.update_target(
                        server,
                        _tvid,
                        state=_WAIT_DEF_Q,
                        farm_list_name=pending_list_name,
                        fail_reason="",
                        next_scout_after=None,
                        slot_active=0,
                        updated_at=ts,
                    )
                    _w_enrolled.append(f"{_xy[0]}|{_xy[1]}")
                waiting_coords.add(_xy)
            if _w_enrolled or _w_skipped_growing:
                print(
                    f"dead_farm: waiting scout enrollment enrolled={_w_enrolled} "
                    f"skipped_growing={_w_skipped_growing} total_waiting_coords={len(waiting_coords)}",
                    flush=True,
                )
    except Exception as _wc_exc:
        print(f"dead_farm: waiting scout enrollment skipped {type(_wc_exc).__name__}: {_wc_exc}", flush=True)

    # Clean up phantom scout-queue rows that belong to own alliance/player or active troop-locked players
    # so the DB scout queue reflects real pending work instead of permanently stalled rows.
    _cleaned_own = 0
    _cleaned_locked = 0
    _own_tags_upper = {str(tag).strip().upper() for tag in own_alliance_names if str(tag).strip()}
    _bs_checkpoint('dead_farm:For')
    for _t in db.list_targets(server):
        _tst = str(_t.get("state") or "")
        _tvid = int(_t["village_id"])
        _taid = _t.get("alliance_id")
        _ttag = str(_t.get("alliance_name") or "").strip().upper()
        _tpid = int(_t.get("player_id") or 0)
        _is_own = (
            (_taid is not None and int(_taid) in own_alliance_ids)
            or (_ttag and _ttag in _own_tags_upper)
            or (_tpid and _tpid in own_player_ids)
        )
        if _is_own and _tst != "excluded":
            db.update_target(
                server,
                _tvid,
                state="excluded",
                fail_reason="own_alliance",
                farm_list_name="",
                slot_active=0,
                next_scout_after=None,
                updated_at=ts,
            )
            _cleaned_own += 1
            continue
        if (
            _tst in ("candidate", "scout_def_queued", "scout_res_queued")
            and (
                (_tpid and _tpid in _scout_locked_pids)
                or (int(_t["x"]), int(_t["y"])) in _scout_locked_xy
            )
        ):
            db.update_target(
                server,
                _tvid,
                state=STATE_SCOUT_FAILED_INACTIVE,
                fail_reason="player_troop_lockout",
                slot_active=0,
                next_scout_after=None,
                updated_at=ts,
            )
            _cleaned_locked += 1
    _bs_checkpoint('dead_farm:If')
    if _cleaned_own or _cleaned_locked:
        print(
            f"dead_farm: cleaned scout backlog own_alliance={_cleaned_own} locked_player={_cleaned_locked}",
            flush=True,
        )

    demolished_wall_res_coords = {
        (int(t["x"]), int(t["y"]))
        for t in db.list_targets(server)
        if str(t.get("state") or "") == "scout_res_queued"
        and t.get("has_defenders") == 0
        and not t.get("resources_json")
        and t.get("residence_level") == 0
        and int(t.get("wall_level") or 0) > 0
        and max(int(t.get("palace_level") or 0), int(t.get("command_center_level") or 0)) == 0
    }
    # Any target already awaiting Wave 2 resource intel (defense known clean) must not be blocked
    # by all_existing_coords (e.g. targets parked in a disabled village's observation list).
    res_queued_coords = {
        (int(t["x"]), int(t["y"]))
        for t in db.list_targets(server)
        if str(t.get("state") or "") == "scout_res_queued"
        and t.get("has_defenders") == 0
    }
    # Targets already on a farm list are normally excluded from scouting. A queued
    # defense/resource scout is different: listed rows such as 88|-74 and stale-wall
    # targets requeued by catapult still need that intel before demolition.
    queued_intel_coords = {
        (int(t["x"]), int(t["y"]))
        for t in db.list_targets(server)
        if str(t.get("state") or "") in ("scout_def_queued", "scout_res_queued")
    }
    scout_actions = plan_next_scouts(
        db,
        server,
        now=ts,
        limit=40,
        excluded_coords=(
            all_existing_coords
            - manual_sword_coords
            - observation_coords
            - waiting_coords
            - demolished_wall_res_coords
            - res_queued_coords
            - queued_intel_coords
        ),
        excluded_alliances=excl_alliances,
        excluded_players=excl_players,
        locked_player_ids=_scout_locked_pids,
        locked_coords=_scout_locked_xy,
    )
    _bs_checkpoint('dead_farm:If')
    if _scout_locked_pids:
        print(
            f"dead_farm: scout plan excludes {len(_scout_locked_pids)} troop-locked players "
            f"({len(_scout_locked_xy)} villages)",
            flush=True,
        )
    scout_dispatches: list[dict[str, Any]] = []
    _OUTGOING_SCOUT_CACHE.clear()
    _bs_checkpoint('dead_farm:For')
    for act in scout_actions:
        _bs_checkpoint('dead_farm:for act in scout_actions:')
        if villages_list:
            nearest_raider = min(
                villages_list,
                key=lambda v: ((v.x - act.x) ** 2 + (v.y - act.y) ** 2, v.village_id),
            )
            chosen = select_scout_village_for_raider(
                nearest_raider,
                act.x,
                act.y,
                villages_list,
                raid_villages=raid_villages_cfg,
                scout_villages=scout_villages_cfg,
                map_radius=map_radius,
            )
        else:
            chosen = None
        if chosen is None:
            scout_dispatches.append({
                "target_village_id": act.village_id,
                "mode": act.mode,
                "skipped": True,
                "reason": "no_configured_scout_village_available",
            })
            continue
        sv, scout_unit = chosen
        outgoing = None if effective_dry_run else outgoing_scout_targets(page, sv.village_id)
        if outgoing is not None and (int(act.x), int(act.y)) in outgoing:
            # A scout to this target is already on its way, but the rally overview cannot
            # distinguish defense vs resources. Do not duplicate it right now; recheck soon
            # so a leftover defense scout cannot strand a queued resource scout for 30h.
            from travian.modules.dead_farm_scout import SCOUT_OUTGOING_RECHECK_HOURS, scout_dispatch_deadline
            print(
                f"dead_farm: scout already outgoing vid={act.village_id} ({act.x}|{act.y}) mode={act.mode}; "
                f"not sending again (recheck in {SCOUT_OUTGOING_RECHECK_HOURS:g}h)",
                flush=True,
            )
            scout_dispatches.append({
                "target_village_id": act.village_id,
                "source_village_id": sv.village_id,
                "target_x": act.x,
                "target_y": act.y,
                "mode": act.mode,
                "sent": True,
                "already_outgoing": True,
            })
            if not effective_dry_run:
                try:
                    db.update_target(
                        server,
                        int(act.village_id),
                        next_scout_after=scout_dispatch_deadline(float(ts), already_outgoing=True),
                    )
                except Exception as exc:
                    print(f"dead_farm: failed marking scout outgoing recheck vid={act.village_id}: {exc}", flush=True)
            continue
        try:
            scout_dispatches.append(
                send_scout_wave(
                    page,
                    source_village_id=sv.village_id,
                    target_x=act.x,
                    target_y=act.y,
                    scout_unit=scout_unit,
                    mode=act.mode,
                    dry_run=effective_dry_run,
                )
            )
        except Exception as exc:
            scout_dispatches.append({
                "target_village_id": act.village_id,
                "source_village_id": sv.village_id,
                "target_x": act.x,
                "target_y": act.y,
                "mode": act.mode,
                "sent": False,
                "error": str(exc),
            })
        # Mark a dispatched scout as outstanding so later cycles do not send it again
        # before its report arrives (duplicate scouting). Deadline: one round-trip window.
        last = scout_dispatches[-1] if scout_dispatches else {}
        last["target_village_id"] = int(act.village_id)
        last["target_x"], last["target_y"] = int(act.x), int(act.y)
        if (
            not last.get("sent")
            and not last.get("skipped")
            and not effective_dry_run
            and str(last.get("error") or "") in ("confirm button missing", "confirm click failed")
        ):
            # The confirm page can be misread while the wave actually left. Trust the rally point
            # overview: if a scout to this target is now outgoing, the send succeeded.
            now_outgoing = outgoing_scout_targets(page, sv.village_id, refresh=True)
            if now_outgoing is not None and (int(act.x), int(act.y)) in now_outgoing:
                print(
                    f"dead_farm: scout confirmed by rally overview vid={act.village_id} ({act.x}|{act.y}) "
                    f"mode={act.mode} after confirm button missing",
                    flush=True,
                )
                last["sent"] = True
                last["confirmed_by_overview"] = True
        elif last.get("sent") and not effective_dry_run and outgoing is not None:
            outgoing.add((int(act.x), int(act.y)))
        if last.get("sent") and not effective_dry_run:
            from travian.modules.dead_farm_scout import scout_dispatch_deadline
            tag = " (confirmed_by_overview)" if last.get("confirmed_by_overview") else ""
            print(
                f"dead_farm: scout SENT vid={act.village_id} ({act.x}|{act.y}) "
                f"from={sv.village_id} mode={act.mode}{tag}",
                flush=True,
            )
            try:
                db.update_target(
                    server,
                    int(act.village_id),
                    next_scout_after=scout_dispatch_deadline(float(ts), already_outgoing=False),
                )
            except Exception as exc:
                print(f"dead_farm: failed marking scout in-flight vid={act.village_id}: {exc}", flush=True)
        elif not last.get("sent") and not last.get("skipped") and not effective_dry_run:
            err = str(last.get("error") or "not_sent")[:120]
            if last.get("target_missing"):
                # The game says there is no village at these coordinates (deleted). Retire the
                # target so it stops occupying plan slots; nothing to retry.
                from travian.modules.dead_farm_scout import STATE_EXCLUDED
                print(
                    f"dead_farm: scout target gone vid={act.village_id} ({act.x}|{act.y}) "
                    f"mode={act.mode} error={err}; retiring target",
                    flush=True,
                )
                try:
                    db.update_target(
                        server,
                        int(act.village_id),
                        state=STATE_EXCLUDED,
                        fail_reason="target_missing",
                        updated_at=float(ts),
                    )
                except Exception as exc:
                    print(f"dead_farm: failed retiring scout vid={act.village_id}: {exc}", flush=True)
            else:
                # Transient failure (DOM/selector/timeout): log it and retry next cycle. Only a
                # target that keeps failing is backed off, so one bad page cannot starve the queue.
                from travian.modules.dead_farm_scout import (
                    SCOUT_SEND_FAIL_BACKOFF_HOURS,
                    SCOUT_SEND_FAIL_BACKOFF_AFTER,
                )
                key = (str(server), int(act.village_id))
                fails = _SCOUT_SEND_FAILURES.get(key, 0) + 1
                _SCOUT_SEND_FAILURES[key] = fails
                note = ""
                if fails >= SCOUT_SEND_FAIL_BACKOFF_AFTER:
                    note = f"; {fails} consecutive failures, backing off {SCOUT_SEND_FAIL_BACKOFF_HOURS:g}h"
                    _SCOUT_SEND_FAILURES[key] = 0
                    try:
                        db.update_target(
                            server,
                            int(act.village_id),
                            next_scout_after=float(ts) + SCOUT_SEND_FAIL_BACKOFF_HOURS * 3600.0,
                        )
                    except Exception as exc:
                        print(f"dead_farm: failed backing off scout vid={act.village_id}: {exc}", flush=True)
                print(
                    f"dead_farm: scout send failed vid={act.village_id} ({act.x}|{act.y}) "
                    f"mode={act.mode} error={err}{note}",
                    flush=True,
                )
                if fails < SCOUT_SEND_FAIL_BACKOFF_AFTER:
                    try:
                        db.update_target(
                            server,
                            int(act.village_id),
                            next_scout_after=None,
                        )
                    except Exception as exc:
                        print(f"dead_farm: failed clearing scout retry vid={act.village_id}: {exc}", flush=True)
        elif last.get("sent"):
            _SCOUT_SEND_FAILURES.pop((str(server), int(act.village_id)), None)

    # 2c. Ingest raid reports for active auto-dead-probe / tiered targets into raid_history
    all_targets = db.list_targets(server)
    _bs_checkpoint('dead_farm:If')
    if page is not None and live_slots is not None:
        _vid_by_xy = {(int(t["x"]), int(t["y"])): int(t["village_id"]) for t in all_targets}
        _lname_by_lid = {
            int(fl["id"]): str(fl.get("name") or "").strip()
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None
        }
        _v_by_lid = {
            int(fl["id"]): int(fl["village_id"])
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None and fl.get("village_id") is not None
        }
        probe_entries: list[tuple[int, int, str]] = []
        _LIVE_SYNC_SEEN.clear()
        for sl in live_slots:
            if sl.get("x") is None or sl.get("y") is None:
                continue
            lid = sl.get("list_id")
            lname = str(sl.get("list_name") or (_lname_by_lid.get(int(lid), "") if lid is not None else "")).strip()
            if not is_managed_dead_farm_list(lname):
                continue
            svid = sl.get("village_id")
            if svid is None and lid is not None:
                svid = _v_by_lid.get(int(lid))
            tvid = _vid_by_xy.get((int(sl["x"]), int(sl["y"])))
            if svid is not None and tvid is not None:
                # Keep SQLite farm_list_name & slot_active in sync with live in-game state.
                # A coordinate can sit on several managed lists (e.g. inactive probe copy plus
                # active tiered row): the active slot wins, then tiered > probe > failed > pending.
                _sync_live_slot_state(db, server, tvid, lname, bool(sl.get("active")), pending_list_name, failed_list_name)
                # Inactive rows too: a row the sword rule just closed still has the red/yellow
                # report that must reach raid_history so the target gets locked out.
                if lname.lower() not in {pending_list_name.lower(), failed_list_name.lower()}:
                    probe_entries.append((tvid, int(svid), lname))

    # 2d. Red/yellow sword lockout. A raid that lost troops (yellow) or lost the fight (red) on an
    # auto-dead target means it is defended: the target leaves scouted_ready for good-until-rescout
    # and is routed to auto-dead-failed (inactive). Evidence is raid_history (latest raid) plus the
    # live lastRaid icon of every managed slot of that target (covers sword closes whose report was
    # not ingested yet). Without this the target stayed scouted_ready/probe and surplus rebalance
    # re-opened it every cycle (live -20|97, raid_history id=357 red at 17:38, re-raided 19:19).
    sword_locked: dict[int, str] = {}
    zero_haul_locked: set[int] = set()
    raid_summary: dict[int, dict] = {}
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.patrol import sword_color as _sword_color

        raid_summary = db.raid_sword_summary(server)
        live_sword_by_tvid: dict[int, str] = {}
        live_sword_active: dict[int, bool] = {}
        live_sword_at: dict[int, float] = {}
        from travian.modules.patrol import _unix_time as _sw_unix
        for sl in live_slots or []:
            if sl.get("x") is None or sl.get("y") is None:
                continue
            lid = sl.get("list_id")
            lname = str(sl.get("list_name") or "").strip()
            if not lname and lid is not None:
                for fl in live_farm_lists or []:
                    if fl.get("id") is not None and int(fl["id"]) == int(lid):
                        lname = str(fl.get("name") or "").strip()
                        break
            if not _is_raid_history_list(lname) or lname.lower() in {
                pending_list_name.lower(),
                failed_list_name.lower(),
            }:
                continue
            colour = _sword_color(sl.get("raid_class")) or _sword_color(sl.get("icon"))
            if colour in {"red", "yellow", "green"}:
                tvid = next(
                    (int(t["village_id"]) for t in all_targets if int(t["x"]) == int(sl["x"]) and int(t["y"]) == int(sl["y"])),
                    None,
                )
                if tvid is not None:
                    # An active row shows the target's current lastRaid; inactive copies (old
                    # village after a move) can carry a stale icon, so active rows win.
                    is_act = bool(sl.get("active"))
                    prev = live_sword_by_tvid.get(tvid)
                    prev_act = live_sword_active.get(tvid, False)
                    rank = {"green": 0, "yellow": 1, "red": 2}
                    at = _sw_unix(sl.get("raid_at"))
                    at = float(at) if at is not None else -1.0
                    prev_at = live_sword_at.get(tvid, -1.0)
                    # The newest lastRaid describes the target now; ties fall back to active/worse colour.
                    if (
                        prev is None
                        or at > prev_at
                        or (at == prev_at and ((is_act and not prev_act) or (is_act == prev_act and rank[colour] > rank[prev])))
                    ):
                        live_sword_by_tvid[tvid] = colour
                        live_sword_active[tvid] = is_act
                        live_sword_at[tvid] = at
        from travian.modules.observation_scout import observation_restarted_at as _sw_restarted_at
        _def_status_by_tvid = db.latest_defense_scout_status(server)
        _obs_clean_released: set[int] = set()
        for t in all_targets:
            tvid = int(t["village_id"])
            _sw_restart = _sw_restarted_at(t)
            _sw_item = raid_summary.get(tvid) or {}
            latest = _sw_item.get("latest_sword")
            colour = live_sword_by_tvid.get(tvid)
            _sw_raid_at = -1.0
            if colour in {"red", "yellow"}:
                _sw_raid_at = float(live_sword_at.get(tvid, -1.0))
            elif latest in {"red", "yellow"}:
                _sw_raid_at = float(_sw_item.get("last_raid_at") or -1.0)
            if _sw_restart > 0:
                if colour is not None and live_sword_at.get(tvid, -1.0) <= _sw_restart:
                    colour = None
                _sw_hist_at = _sw_item.get("last_raid_at")
                if _sw_hist_at is None or float(_sw_hist_at) <= _sw_restart:
                    latest = None
            if colour == "green":
                # The live lastRaid is newer than anything in raid_history: a later green raid
                # means the earlier red/yellow report no longer describes the target.
                colour = None
            elif colour is None and latest in {"red", "yellow"}:
                colour = latest
            if colour is None:
                continue
            # An observation target whose newest defense scout strictly post-dates the red/yellow
            # raid and proved has_defenders == 0 lost troops to passive wall/residence defense (or
            # troops that are now gone). Do not keep re-locking it as raid_red/yellow_sword so
            # observation_scout can finish catapulting or restart it once demolished.
            _xy_t = (int(t["x"]), int(t["y"]))
            if _xy_t in observation_coords and _sw_raid_at > 0.0:
                _d_ts, _d_has_def = _def_status_by_tvid.get(tvid, (0.0, None))
                if _d_has_def == 0 and _d_ts > _sw_raid_at:
                    _obs_clean_released.add(tvid)
                    continue
            sword_locked[tvid] = colour
            reason = f"raid_{colour}_sword"
            if (
                t.get("state") != STATE_SCOUT_FAILED_INACTIVE
                or str(t.get("fail_reason") or "") != reason
                or int(t.get("slot_active") or 0) != 0
            ):
                from travian.modules.dead_farm_scout import (
                    has_complete_defense_intel as _sw_has_def,
                    sword_lock_rescout_cooldown_seconds as _sw_cd_s,
                )
                _sw_base_cd = float(get_param(config, "dead_farm.rescout_cooldown_hours"))
                _sw_cd = (
                    _sw_cd_s(_sw_base_cd)
                    if (_sw_has_def(t) and t.get("resources_json"))
                    else _sw_base_cd * 3600.0
                )
                db.update_target(
                    server,
                    tvid,
                    state=STATE_SCOUT_FAILED_INACTIVE,
                    farm_list_name=failed_list_name,
                    slot_active=0,
                    fail_reason=reason,
                    has_defenders=1,
                    next_scout_after=float(ts) + _sw_cd,
                    updated_at=ts,
                )
        # A green report releases a sword lock only when the central policy admits the target.
        from travian.modules.target_admission import load_policy as _release_policy_load
        _release_policy = _release_policy_load(db.db_path, server, config=config)
        released = _release_policy.sword_releases(
            db, server, all_targets, sword_locked, live_sword_by_tvid, raid_summary,
            _obs_clean_released, ts,
        )
        if released:
            all_targets = db.list_targets(server)
            print("dead_farm: sword lockout released (latest green) " + " ".join(released), flush=True)
        if sword_locked:
            all_targets = db.list_targets(server)
            print(
                "dead_farm: sword lockout "
                + " ".join(
                    f"{t['x']}|{t['y']}:{sword_locked[int(t['village_id'])]}"
                    for t in all_targets
                    if int(t["village_id"]) in sword_locked
                ),
                flush=True,
            )
    except Exception as exc:
        print(f"dead_farm: sword lockout skipped {type(exc).__name__}: {exc}", flush=True)

    _bs_checkpoint('dead_farm:2e. Repeated zero-haul green raids the target is protected e')
    # 2e. Repeated zero-haul green raids: the target is protected (e.g. Gaul Cranny holds the
    # resources: live Jeanette -24|69 returned 0/3000 on 3 green raids with 9,200 scouted).
    # Probe sizing used the scout estimate, so such rows kept sending empty waves. After
    # ZERO_HAUL_LOCK_RAIDS consecutive green raids with haul 0 (carry > 0), park the target in
    # auto-dead-failed (inactive) with fail_reason=zero_haul_cranny for a cooldown, then allow a
    # fresh probe.
    try:
        from travian.modules.dead_farm_scout import cranny_rescout_cooldown_seconds as _cranny_cd_s

        zero_notes = []
        cooldown_s = _cranny_cd_s(float(get_param(config, "dead_farm.rescout_cooldown_hours")))
        live_zero_booty: dict[int, int] = {}
        live_booty_positive: set[int] = set()
        live_rows_seen: set[int] = set()
        try:
            from travian.modules.patrol import _unix_time as _zt_unix, sword_color as _zt_sword

            _zt_lname = {
                int(fl["id"]): str(fl.get("name") or "").strip()
                for fl in (live_farm_lists or [])
                if fl.get("id") is not None
            }
            _zt_vid = {(int(t["x"]), int(t["y"])): int(t["village_id"]) for t in all_targets}
            for sl in live_slots or []:
                if sl.get("x") is None or sl.get("y") is None:
                    continue
                lid = sl.get("list_id")
                lname = str(sl.get("list_name") or (_zt_lname.get(int(lid), "") if lid is not None else "")).strip()
                if not is_managed_dead_farm_list(lname) or lname.lower() in {
                    pending_list_name.lower(),
                    failed_list_name.lower(),
                }:
                    continue
                _seen = sl.get("target_id") or _zt_vid.get((int(sl["x"]), int(sl["y"])))
                if _seen:
                    live_rows_seen.add(int(_seen))
                tb = _slot_total_booty(sl)
                if tb is None:
                    continue
                raids, booty = tb
                # Locked rows are inactive, so loot evidence is read from inactive copies too.
                if booty > 0:
                    _pos = sl.get("target_id") or _zt_vid.get((int(sl["x"]), int(sl["y"])))
                    if _pos:
                        live_booty_positive.add(int(_pos))
                if not sl.get("active"):
                    continue
                if raids < ZERO_HAUL_LOCK_RAIDS or booty != 0:
                    continue
                colour = _zt_sword(sl.get("raid_class")) or _zt_sword(sl.get("icon"))
                if colour != "green":
                    continue
                tvid = sl.get("target_id") or _zt_vid.get((int(sl["x"]), int(sl["y"])))
                if not tvid:
                    continue
                tvid = int(tvid)
                live_zero_booty[tvid] = raids
            # After a zero-haul cooldown ends the target gets a fresh probe: only count the
            # live totalBooty again when the row's latest raid happened after that cooldown.
            for t in all_targets:
                tvid = int(t["village_id"])
                reason = str(t.get("fail_reason") or "")
                if tvid not in live_zero_booty or not reason.startswith("zero_haul_cranny"):
                    continue
                try:
                    until = float(reason.split(":", 1)[1])
                except (IndexError, ValueError):
                    until = None
                if until is None or float(ts) < until:
                    continue
                latest = None
                for sl in live_slots or []:
                    if sl.get("x") is None or sl.get("y") is None:
                        continue
                    if _zt_vid.get((int(sl["x"]), int(sl["y"]))) != tvid:
                        continue
                    rt = _zt_unix(sl.get("raid_at"))
                    if rt is not None and (latest is None or rt > latest):
                        latest = rt
                if latest is None or latest <= until:
                    live_zero_booty.pop(tvid, None)
        except Exception as exc:
            print(f"dead_farm: live totalBooty zero-haul check skipped {type(exc).__name__}: {exc}", flush=True)
            live_zero_booty = {}
        from travian.modules.observation_scout import (
            OBS_CRANNY as _DF_OBS_CRANNY,
            _resources as _df_res,
            lootable_above_cranny as _df_loot_above,
        )
        try:
            _res_scout_ts = db.latest_resource_scout_timestamps(server)
        except Exception:
            _res_scout_ts = {}
        cranny_released_vids: set[int] = set()
        released_notes = []
        for t in all_targets:
            tvid = int(t["village_id"])
            reason = str(t.get("fail_reason") or "")
            if tvid in sword_locked:
                continue
            if reason.startswith(_DF_OBS_CRANNY):
                _loot = _df_loot_above(_df_res(t))
                if _loot is not None and _loot > 0:
                    db.update_target(
                        server,
                        tvid,
                        state="scouted_ready",
                        fail_reason="",
                        next_scout_after=None,
                        updated_at=ts,
                    )
                    cranny_released_vids.add(tvid)
                    released_notes.append(f"{t['x']}|{t['y']}(loot={_loot})")
                continue
            if not reason.startswith("zero_haul_cranny"):
                continue
            item = raid_summary.get(tvid) or {}
            _rs_at = float(_res_scout_ts.get(tvid) or 0.0)
            _last_raid_at = float(item.get("last_raid_at") or 0.0)
            _loot = _df_loot_above(_df_res(t))
            # A newer resource scout showing lootable > 0 supersedes older zero-haul raids.
            if _loot is not None and _loot > 0 and _rs_at > 0 and _rs_at > _last_raid_at:
                db.update_target(
                    server,
                    tvid,
                    state="scouted_ready",
                    fail_reason="",
                    next_scout_after=None,
                    updated_at=ts,
                )
                cranny_released_vids.add(tvid)
                released_notes.append(f"{t['x']}|{t['y']}(scout_loot={_loot})")
                continue
            # A cranny lock is wrong when the row's in-game totalBooty shows loot and the
            # (deduplicated) history no longer ends in ZERO_HAUL_LOCK_RAIDS zero-haul greens.
            if (
                (
                    tvid in live_booty_positive
                    # Clutter cleanup deletes locked inactive rows, so a wrongly locked target can
                    # lose its slot; then its own raid history showing loot is the evidence.
                    or (tvid not in live_rows_seen and bool(item.get("confirmed_green_haul")))
                )
                and tvid not in live_zero_booty
                and int(item.get("trailing_green_zero") or 0) < ZERO_HAUL_LOCK_RAIDS
            ):
                db.update_target(
                    server,
                    tvid,
                    state="scouted_ready",
                    fail_reason="",
                    updated_at=ts,
                )
                released_notes.append(f"{t['x']}|{t['y']}")
        if released_notes:
            all_targets = db.list_targets(server)
            print("dead_farm: zero-haul lock released (loot seen) " + " ".join(released_notes[:30]), flush=True)
        for t in all_targets:
            tvid = int(t["village_id"])
            if tvid in sword_locked or tvid in cranny_released_vids:
                continue
            if (int(t["x"]), int(t["y"])) in observation_coords:
                # Observation targets are zero-haul by definition; locking them here overwrote the
                # observation scout enrollment (live 19:05: 48 of 52 became scout_failed_inactive).
                # Their cranny decision is made by observation_scout from the scout report.
                continue
            item = raid_summary.get(tvid) or {}
            reason = str(t.get("fail_reason") or "")
            from travian.modules.observation_scout import is_cranny_blocked

            if is_cranny_blocked(t):
                # Never overwrite observation_cranny_gt_warehouse with zero_haul_cranny:<until>;
                # otherwise a later crop-overflow wave clears fail_reason and reopens the target.
                zero_haul_locked.add(tvid)
                continue
            restarted_at = 0.0
            if reason.startswith("observation_restarted:"):
                from travian.modules.observation_scout import observation_restarted_at

                restarted_at = observation_restarted_at(t)
                last_at = item.get("last_raid_at")
                if restarted_at > 0 and (last_at is None or float(last_at) <= restarted_at):
                    continue
            if reason.startswith("zero_haul_cranny"):
                # fail_reason keeps the cooldown end ("zero_haul_cranny:<until>") because the
                # scout flow reuses next_scout_after for in-flight scout deadlines.
                try:
                    until = float(reason.split(":", 1)[1])
                except (IndexError, ValueError):
                    until = None
                if t.get("state") == STATE_SCOUT_FAILED_INACTIVE and until is not None and float(ts) < until:
                    zero_haul_locked.add(tvid)
                    continue
                # Cooldown over (or the scout flow already moved it on): only lock again when a
                # raid recorded after the cooldown ended was itself a zero-haul green raid.
                last_at = item.get("last_raid_at")
                if until is None or last_at is None or float(last_at) <= until:
                    continue
            if restarted_at > 0:
                zero_streak = db.trailing_green_zero_since(server, tvid, restarted_at)
                live_zero = None
                by_history = zero_streak >= ZERO_HAUL_LOCK_RAIDS
                by_live = False
            else:
                _rs_at = float(_res_scout_ts.get(tvid) or 0.0)
                _loot = _df_loot_above(_df_res(t))
                _last_raid_at = float(item.get("last_raid_at") or 0.0)
                if _loot is not None and _loot > 0 and _rs_at > 0:
                    # Only zero-haul raids AFTER the latest lootable resource scout can re-lock.
                    zero_streak = db.trailing_green_zero_since(server, tvid, _rs_at)
                    live_zero = live_zero_booty.get(tvid) if _last_raid_at > _rs_at else None
                    by_history = zero_streak >= ZERO_HAUL_LOCK_RAIDS
                    by_live = live_zero is not None
                else:
                    zero_streak = int(item.get("trailing_green_zero") or 0)
                    live_zero = live_zero_booty.get(tvid)
                    by_history = zero_streak >= ZERO_HAUL_LOCK_RAIDS
                    # Safety net: the slot's in-game totalBooty counts every raid on that row. A row with
                    # >= ZERO_HAUL_LOCK_RAIDS raids and 0 total booty whose latest raid was green is
                    # cranny-protected even when report history lagged or never got ingested
                    # (live v=18256 auto-dead-probe 6|-20: 15 raids, 0 booty, still active).
                    by_live = live_zero is not None
            if by_history or by_live:
                zero_haul_locked.add(tvid)
                zero_notes.append(
                    f"{t['x']}|{t['y']}:{zero_streak}"
                    + (f"/tb{live_zero}" if by_live else "")
                )
                db.update_target(
                    server,
                    tvid,
                    state=STATE_SCOUT_FAILED_INACTIVE,
                    farm_list_name=failed_list_name,
                    slot_active=0,
                    fail_reason=f"zero_haul_cranny:{float(ts) + cooldown_s:.0f}",
                    next_scout_after=float(ts) + cooldown_s,
                    updated_at=ts,
                )
        if zero_haul_locked:
            all_targets = db.list_targets(server)
            print(
                f"dead_farm: zero-haul lockout locked={len(zero_haul_locked)} new=" + " ".join(zero_notes[:30]),
                flush=True,
            )
    except Exception as exc:
        print(f"dead_farm: zero-haul lockout skipped {type(exc).__name__}: {exc}", flush=True)

    # 3. Per-village probe-first & efficiency-tiered allocation + diff plans
    metrics_by_vid = {
        int(t["village_id"]): db.get_raid_metrics(server, int(t["village_id"]), window_hours=haul_window, now=ts)
        for t in all_targets
    }
    per_village_plans: dict[int, PerVillagePlan] = plan_per_village_dead_farms(
        all_targets,
        villages_list,
        raid_villages=raid_villages_cfg,
        scout_villages=scout_villages_cfg,
        raid_metrics_by_vid=metrics_by_vid,
        probe_min_raids=probe_min_raids,
        min_efficiency_ratio=min_eff,
        world_speed=float(get_param(config, "dead_farm.world_speed")),
        troop_speed_multiplier=float(get_param(config, "dead_farm.troop_speed_multiplier")),
        wave_interval_minutes=float(get_param(config, "dead_farm.wave_interval_minutes")),
        max_expected_loss=float(get_param(config, "dead_farm.max_zero_loss_rate")),
        map_radius=map_radius,
        excluded_coords=external_coords,
        max_probe_wave_troops=max_probe_wave,
        max_wave_troops=max_wave,
        excluded_alliances=excl_alliances,
        excluded_players=excl_players,
    )

    # 2b. 1-hour recent raid report fast-track & loss-pause (position_details.php)
    from travian.modules.dead_farm_planner import DeadFarmOption, is_target_excluded
    excluded_vids = {
        int(t["village_id"])
        for t in all_targets
        if is_target_excluded(t, excl_alliances, excl_players)
    }
    fast_track_by_raider: dict[int, list[DeadFarmOption]] = {vid: [] for vid in per_village_plans}
    raider_objs_ft = [v for v in villages_list if v.village_id in per_village_plans]
    _bs_checkpoint('dead_farm:If')
    if page is not None and not effective_dry_run and raider_objs_ft:
        from datetime import datetime as _dt
        from urllib.parse import urljoin as _urljoin
        from travian.modules.dead_farm_map import toroidal_distance as _tdist
        from travian.modules.dead_farm_recent import (
            evaluate_recent_reports,
            map_prior_raid_troops,
            parse_position_reports_html,
            parse_shared_raid_report_html,
        )
        from travian.modules.dead_farm_scout import STATE_CANDIDATE, STATE_SCOUT_DEF_QUEUED
        from travian.modules.patrol import _goto as _p_goto

        # Prioritize scout-failed / scout_def_queued / nearest candidates (capped at 10 per cycle)
        already_allocated = {
            o.target_village_id
            for vp in per_village_plans.values()
            for o in (list(vp.probe_allocations) + list(vp.tiered_allocations))
        }
        ft_candidates = [
            t for t in all_targets
            if int(t["village_id"]) not in excluded_vids
            and int(t["village_id"]) not in already_allocated
            and (int(t["x"]), int(t["y"])) not in external_coords
            and t.get("state") in {STATE_SCOUT_FAILED_INACTIVE, STATE_SCOUT_DEF_QUEUED, STATE_CANDIDATE}
            and str(t.get("fail_reason") or "") != "recent_raid_loss"
        ]
        # Prefer recently scout-failed (like 01 -68|-117) then nearest
        ft_candidates.sort(
            key=lambda t: (
                0 if t.get("state") == STATE_SCOUT_FAILED_INACTIVE else 1,
                min(_tdist(r.x, r.y, int(t["x"]), int(t["y"]), map_radius=map_radius) for r in raider_objs_ft),
            )
        )
        now_local = _dt.now()
        for t in ft_candidates[:10]:
            _bs_checkpoint('dead_farm:for t in ft_candidates[:10]:')
            tx, ty = int(t["x"]), int(t["y"])
            tvid = int(t["village_id"])
            try:
                pos_url = f"{server.rstrip('/')}/position_details.php?x={tx}&y={ty}"
                _p_goto(page, pos_url)
                page.wait_for_timeout(500)
                pos_html = page.content() or ""
                entries = parse_position_reports_html(pos_html, now_dt=now_local)
                dec = evaluate_recent_reports(entries, max_age_minutes=60.0)
                if dec.decision == "pause_loss":
                    db.update_target(
                        server,
                        tvid,
                        state=STATE_SCOUT_FAILED_INACTIVE,
                        farm_list_name=failed_list_name,
                        slot_active=0,
                        fail_reason="recent_raid_loss",
                        updated_at=ts,
                    )
                elif dec.decision == "fast_track" and dec.report_href:
                    rep_url = _urljoin(server.rstrip("/") + "/", dec.report_href)
                    _p_goto(page, rep_url)
                    page.wait_for_timeout(500)
                    intel = parse_shared_raid_report_html(page.content() or "")
                    if intel is None:
                        continue
                    if intel.total_losses > 0:
                        db.update_target(
                            server,
                            tvid,
                            state=STATE_SCOUT_FAILED_INACTIVE,
                            farm_list_name=failed_list_name,
                            slot_active=0,
                            fail_reason="recent_raid_loss",
                            updated_at=ts,
                        )
                        continue
                    nearest_r = min(
                        raider_objs_ft,
                        key=lambda r: (_tdist(r.x, r.y, tx, ty, map_radius=map_radius), r.village_id),
                    )
                    ft_inventory = dict(nearest_r.available_troops)
                    for _u, _c in (getattr(nearest_r, "roster_troops", None) or {}).items():
                        ft_inventory[_u] = max(int(ft_inventory.get(_u, 0) or 0), int(_c or 0))
                    mapped = map_prior_raid_troops(
                        intel,
                        nearest_r.tribe,
                        ft_inventory,
                        max_wave_troops=max_probe_wave,
                    )
                    if mapped is None:
                        continue
                    u_name, u_cnt = mapped
                    fast_track_by_raider[nearest_r.village_id].append(
                        DeadFarmOption(
                            target_village_id=tvid,
                            target_x=tx,
                            target_y=ty,
                            source_village_id=nearest_r.village_id,
                            source_village_name=nearest_r.name,
                            tribe=nearest_r.tribe,
                            unit=u_name,
                            category="cavalry",
                            n_min=u_cnt,
                            wave_troops=u_cnt,
                            waves_in_flight=1,
                            committed_troops=u_cnt,
                            distance=_tdist(nearest_r.x, nearest_r.y, tx, ty, map_radius=map_radius),
                            round_trip_hr=1.0,
                            tied_up_crop=float(u_cnt),
                            expected_haul=float(dec.loot or dec.carry or u_cnt * 50),
                            haul_source="recent_report_1h",
                            efficiency_ratio=5.0,
                            net_resources_per_hr=float(dec.loot or u_cnt * 50),
                            marginal_yield_per_troop_hr=10.0,
                            off_loss_rate=0.0,
                        )
                    )
            except Exception as exc:
                print(f"dead_farm: recent-report check failed for {tx}|{ty}: {exc}", flush=True)

    # Route scout-failed targets to their nearest enabled raiding village's auto-dead-failed list
    failed_by_raider: dict[int, set[int]] = {vid: set() for vid in per_village_plans}
    raider_objs = [v for v in villages_list if v.village_id in per_village_plans]
    _bs_checkpoint('dead_farm:If')
    if raider_objs:
        from travian.modules.dead_farm_map import toroidal_distance
        for t in all_targets:
            if t.get("state") == STATE_SCOUT_FAILED_INACTIVE:
                tx, ty = int(t["x"]), int(t["y"])
                if (tx, ty) in external_coords:
                    continue
                nearest = min(
                    raider_objs,
                    key=lambda r: (toroidal_distance(r.x, r.y, tx, ty, map_radius=map_radius), r.village_id),
                )
                failed_by_raider[nearest.village_id].add(int(t["village_id"]))

    # Map live in-game managed slots by (raider_village_id -> target_village_id -> slot info)
    live_slots_by_village: dict[int, dict[int, dict]] | None = None
    _bs_checkpoint('dead_farm:If')
    if existing_slots_by_village is None and live_slots is not None:
        live_slots_by_village = {}
        vid_by_coord = {(int(t["x"]), int(t["y"])): int(t["village_id"]) for t in all_targets}
        lname_by_lid = {
            int(fl["id"]): str(fl.get("name") or "").strip()
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None
        }
        v_by_lid = {
            int(fl["id"]): int(fl["village_id"])
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None and fl.get("village_id") is not None
        }
        for sl in live_slots:
            if sl.get("x") is None or sl.get("y") is None:
                continue
            lid = sl.get("list_id")
            lname = str(sl.get("list_name") or (lname_by_lid.get(int(lid), "") if lid is not None else "")).strip()
            if not is_managed_dead_farm_list(lname):
                continue
            svid = sl.get("village_id")
            if svid is None and lid is not None:
                svid = v_by_lid.get(int(lid))
            tvid = vid_by_coord.get((int(sl["x"]), int(sl["y"])))
            if svid is not None and tvid is not None:
                raw_troops = sl.get("troops")
                sl_unit = sl.get("unit")
                if isinstance(raw_troops, dict):
                    pos = [(str(k), int(v)) for k, v in raw_troops.items() if int(v or 0) > 0]
                    if not sl_unit and pos:
                        sl_unit = pos[0][0]
                    sl_troops = sum(v for _, v in pos)
                else:
                    sl_troops = int(raw_troops or 0)
                _cand_slot = {
                    "list_name": lname,
                    "active": bool(sl.get("active")),
                    "unit": sl_unit,
                    "troops": sl_troops,
                }
                _vmap = live_slots_by_village.setdefault(int(svid), {})
                _vmap[tvid] = _prefer_live_managed_slot(
                    _vmap.get(tvid), _cand_slot, pending_list_name, failed_list_name
                )

    effective_slots_by_village = (
        existing_slots_by_village if existing_slots_by_village is not None else live_slots_by_village
    )

    # 3b. Probe rows on oasis villages must not compete with oasis units: send-time surplus keeps
    # the oasis burst reserve, which on 08 left 21-50 t5 probe rows never fitting. Move such probes
    # (and 1h fast-track probes) onto a unit no active oasis row of that village uses.
    oasis_units_by_village: dict[int, set[str]] = {}
    _bs_checkpoint('dead_farm:Try')
    try:
        from dataclasses import replace as _dc_replace
        from travian.modules.dead_farm_planner import switch_probes_off_oasis_units
        from travian.modules.farm_send import _list_kind_for_priority

        _rows_by_list: dict[str, list] = {}
        for _sl in live_slots or []:
            _rows_by_list.setdefault(str(_sl.get("list_id")), []).append(_sl)
        for _fl in live_farm_lists or []:
            _lid = str(_fl.get("id"))
            _rows = _rows_by_list.get(_lid, [])
            if str(_fl.get("name") or "").strip().lower().startswith("auto-dead-"):
                continue
            if _list_kind_for_priority(_fl, _rows) != "oasis":
                continue
            for _sl in _rows:
                _svid = _sl.get("village_id", _fl.get("village_id"))
                if _svid is None:
                    continue
                for _u, _c in (_sl.get("troops") or {}).items():
                    if int(_c or 0) > 0:
                        oasis_units_by_village.setdefault(int(_svid), set()).add(str(_u))
        for _vid, _ft in list(fast_track_by_raider.items()):
            if _vid in per_village_plans and _ft:
                per_village_plans[_vid] = _dc_replace(
                    per_village_plans[_vid],
                    probe_allocations=list(per_village_plans[_vid].probe_allocations) + list(_ft),
                )
                fast_track_by_raider[_vid] = []
        _changes = switch_probes_off_oasis_units(
            per_village_plans,
            villages_list,
            {int(t["village_id"]): t for t in all_targets},
            oasis_units_by_village,
            raid_metrics_by_vid=metrics_by_vid,
            min_efficiency_ratio=min_eff,
            world_speed=float(get_param(config, "dead_farm.world_speed")),
            troop_speed_multiplier=float(get_param(config, "dead_farm.troop_speed_multiplier")),
            wave_interval_minutes=float(get_param(config, "dead_farm.wave_interval_minutes")),
            max_expected_loss=float(get_param(config, "dead_farm.max_zero_loss_rate")),
            map_radius=map_radius,
            max_probe_wave_troops=max_probe_wave,
        )
        if oasis_units_by_village:
            print(
                "dead_farm: oasis units "
                + ",".join(f"{v}:{'/'.join(sorted(u))}" for v, u in sorted(oasis_units_by_village.items()))
                + f" probes_switched={len(_changes)} "
                + " ".join(f"{t}:{ou}{on}->{nu}{nn}" for _s, t, ou, on, nu, nn in _changes[:20]),
                flush=True,
            )
    except Exception as _exc:
        print(f"dead_farm: probe unit switch skipped {type(_exc).__name__}: {_exc}", flush=True)

    # 3b2. Qualified rows the nearest raider cannot staff from its surplus (after the oasis
    # reserve) are moved to the closest other enabled raider whose surplus covers them, so
    # villages with idle troops (02/09/10) raid instead of leaving safe rows paused on 08.
    rebalanced_coords: set[tuple[int, int]] = set()
    rebalanced_from: dict[tuple[int, int], int] = {}
    rebalanced_to: dict[tuple[int, int], int] = {}
    _bs_checkpoint('dead_farm:Try')
    try:
        import math as _rb_math
        from travian.modules.dead_farm_planner import rebalance_surplus_blocked_allocations
        from travian.modules.dead_farm_map import toroidal_distance as _rb_dist
        from travian.modules.farm_send import _list_kind_for_priority as _rb_kind, oasis_surplus_budget as _rb_surplus

        if live_slots is not None:
            _rb_vill = {int(v.village_id): v for v in villages_list}
            _rb_lists = {str(fl.get("id")): fl for fl in (live_farm_lists or [])}
            _rb_rows: dict[str, list] = {}
            for _sl in live_slots or []:
                _rb_rows.setdefault(str(_sl.get("list_id")), []).append(_sl)
            _rb_budgets: dict[int, dict[str, int]] = {}
            for _vid in per_village_plans:
                _v = _rb_vill.get(int(_vid))
                if _v is None:
                    continue
                _home = {str(u): int(c or 0) for u, c in (_v.available_troops or {}).items()}
                if not _home:
                    continue
                _orows = []
                for _lid, _rows in _rb_rows.items():
                    _fl = _rb_lists.get(_lid) or {}
                    _name = str(_fl.get("name") or "").strip().lower()
                    if _name.startswith("auto-dead-"):
                        continue
                    _sv = _fl.get("village_id")
                    if _sv is None or int(_sv) != int(_vid):
                        continue
                    if "oasis" not in _name and not _name.startswith("brick-iron") and _rb_kind(_fl, _rows) != "oasis":
                        continue
                    for _sl in _rows:
                        _row = dict(_sl)
                        if not _row.get("distance") and _row.get("x") is not None:
                            _row["distance"] = _rb_dist(_v.x, _v.y, int(_row["x"]), int(_row["y"]), map_radius=map_radius)
                        _orows.append(_row)
                from travian.modules.farm_rules import speed_inputs as _rb_speed_inputs
                _fl_rules_rb = ((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {}
                _plan_totals = _fl_rules_rb.get("plan_total") or {}
                _tot = getattr(_v, "roster_troops", None) or _plan_totals.get(str(int(_vid))) or None
                _art_rb, _ts_rb = _rb_speed_inputs(_fl_rules_rb, str(int(_vid)), ts)
                _pend_rb = int((_fl_rules_rb.get("open_pending") or {}).get(str(int(_vid))) or 0)
                _rb_budgets[int(_vid)] = _rb_surplus(
                    _home,
                    _orows,
                    tribe=_v.tribe,
                    total_owned=_tot,
                    world_speed=float(get_param(config, "dead_farm.world_speed")),
                    artifact=_art_rb,
                    ts_level=_ts_rb,
                    open_pending=_pend_rb,
                )
            _rb_active: dict[int, dict[int, bool]] = {}
            for _vid, _slots in (effective_slots_by_village or {}).items():
                for _tvid, _meta in (_slots or {}).items():
                    _ln = str(_meta.get("list_name") or "").lower()
                    if _ln.startswith("auto-dead-") and _ln not in (pending_list_name.lower(), failed_list_name.lower()):
                        prev = (_rb_active.get(int(_vid)) or {}).get(int(_tvid), False)
                        _rb_active.setdefault(int(_vid), {})[int(_tvid)] = bool(_meta.get("active")) or prev
            _rb_targets = {int(t["village_id"]): t for t in all_targets}
            _rb_holders: dict[int, int] = {}
            _rb_holder_active: dict[int, bool] = {}
            for _vid, _slots in (effective_slots_by_village or {}).items():
                for _tvid, _meta in (_slots or {}).items():
                    _ln = str(_meta.get("list_name") or "").lower()
                    if not _ln.startswith("auto-dead-") or _ln in (pending_list_name.lower(), failed_list_name.lower()):
                        continue
                    _is_act = bool(_meta.get("active"))
                    if int(_tvid) not in _rb_holders or (_is_act and not _rb_holder_active.get(int(_tvid))):
                        _rb_holders[int(_tvid)] = int(_vid)
                        _rb_holder_active[int(_tvid)] = _is_act
            per_village_plans, _rb_moves = rebalance_surplus_blocked_allocations(
                per_village_plans,
                villages_list,
                _rb_targets,
                _rb_budgets,
                _rb_active,
                holders=_rb_holders,
                oasis_units_by_village=oasis_units_by_village,
                raid_metrics_by_vid=metrics_by_vid,
                probe_min_raids=probe_min_raids,
                min_efficiency_ratio=min_eff,
                world_speed=float(get_param(config, "dead_farm.world_speed")),
                troop_speed_multiplier=float(get_param(config, "dead_farm.troop_speed_multiplier")),
                wave_interval_minutes=float(get_param(config, "dead_farm.wave_interval_minutes")),
                max_expected_loss=float(get_param(config, "dead_farm.max_zero_loss_rate")),
                map_radius=map_radius,
                max_probe_wave_troops=max_probe_wave,
                max_wave_troops=max_wave,
                max_rebalances=15,
            )
            for _tvid, _src, _dst, _u, _n in _rb_moves:
                _t = _rb_targets.get(int(_tvid))
                if _t is None:
                    continue
                _c = (int(_t["x"]), int(_t["y"]))
                rebalanced_coords.add(_c)
                rebalanced_from[_c] = int(_src)
                rebalanced_to[_c] = int(_dst)
            if _rb_moves:
                print(
                    "dead_farm: surplus rebalance "
                    + " ".join(
                        "%s|%s:%s->%s:%s%s" % (_rb_targets[t]["x"], _rb_targets[t]["y"], a, b, u, n)
                        for t, a, b, u, n in _rb_moves
                    ),
                    flush=True,
                )
    except Exception as _exc:
        print(f"dead_farm: surplus rebalance skipped {type(_exc).__name__}: {_exc}", flush=True)

    _bs_checkpoint('dead_farm:3b3. Wave sizing follows Peters rule troops are driven by BO')
    # 3b3. Wave sizing follows Peter's rule: troops are driven by BOTH the passive-defence
    # minimum (n_min from wall + residence/palace/command centre, for zero losses) AND the
    # lootable resources.
    #  - Unproven auto-dead-probe targets: raw scouted resources may sit in a cranny (live
    #    Jeanette -24|69: 9,200 scouted, 0/3000 hauled), so never size up to the 50-troop probe
    #    cap from them. Send a small zero-loss probe: max(n_min, 5), never above
    #    max(n_min, 10), until a green raid with loot proves the target.
    #  - Proven targets: size from the actual steady haul, max(n_min, ceil(actual_haul / carry)),
    #    so a small-haul target with low wall/residence keeps a small wave.
    try:
        import json as _pc_json
        import math as _pc_math
        from dataclasses import replace as _pc_replace
        from travian.modules.dead_farm_combat import get_unit_stats as _pc_stats

        confirmed_green = {
            vid for vid, item in (raid_summary or {}).items() if item.get("confirmed_green_haul")
        }
        lootable_by_tvid: dict[int, int] = {}
        for _t in all_targets:
            _rj = _t.get("resources_json")
            if not _rj:
                continue
            try:
                _rd = _pc_json.loads(str(_rj))
                if isinstance(_rd, dict) and _rd.get("lootable") is not None:
                    lootable_by_tvid[int(_t["village_id"])] = max(0, int(_rd["lootable"]))
            except Exception:
                pass
        tribe_by_vid = {int(v.village_id): v.tribe for v in villages_list}

        def _floor(opt) -> int:
            return max(1, int(opt.n_min or 1))

        def _resize(opt, n):
            waves = max(1, int(opt.waves_in_flight or 1))
            return _pc_replace(opt, wave_troops=int(n), committed_troops=int(n) * waves)

        def _unproven_size(opt) -> int:
            return unproven_probe_wave_size(opt.n_min, opt.wave_troops)

        def_scouted_by_tvid = {
            int(_t["village_id"]): any(_t.get(k) is not None for k in ("wall_level", "residence_level", "palace_level", "command_center_level"))
            for _t in all_targets
            if _t.get("village_id") is not None
        }

        def _proven_size(opt):
            floor = _floor(opt)
            cur = int(opt.wave_troops or 0)
            if cur < floor:
                return floor
            if not def_scouted_by_tvid.get(int(opt.target_village_id), False):
                # Defense never scouted (wall_level is None): never downsize below proven wave
                return None
            src = str(opt.haul_source or "")
            if not src.startswith("raid_history"):
                return None
            stats = _pc_stats(tribe_by_vid.get(int(opt.source_village_id)), str(opt.unit)) or {}
            carry = int(stats.get("carry") or 0)
            if carry <= 0 or float(opt.expected_haul or 0) <= 0:
                return None
            want = max(floor, int(_pc_math.ceil(float(opt.expected_haul) / carry)))
            return want if cur > want else None

        capped_notes = []
        for _vid, _vp in list(per_village_plans.items()):
            new_probes = []
            for opt in _vp.probe_allocations:
                tvid = int(opt.target_village_id)
                if tvid not in confirmed_green:
                    n = _unproven_size(opt)
                    if n != int(opt.wave_troops or 0):
                        capped_notes.append(f"{opt.target_x}|{opt.target_y}:{opt.wave_troops}->{n}")
                        opt = _resize(opt, n)
                else:
                    n = _proven_size(opt)
                    if n is not None:
                        capped_notes.append(f"{opt.target_x}|{opt.target_y}:{opt.wave_troops}->{n}")
                        opt = _resize(opt, n)
                new_probes.append(opt)
            new_tiered = []
            for opt in _vp.tiered_allocations:
                n = _proven_size(opt)
                if n is not None:
                    capped_notes.append(f"{opt.target_x}|{opt.target_y}:{opt.wave_troops}->{n}")
                    opt = _resize(opt, n)
                new_tiered.append(opt)
            per_village_plans[_vid] = _pc_replace(_vp, probe_allocations=new_probes, tiered_allocations=new_tiered)
        for _vid, _fts in list(fast_track_by_raider.items()):
            new_fts = []
            for o in _fts:
                if int(o.target_village_id) not in confirmed_green:
                    n = _unproven_size(o)
                    o = _resize(o, n) if n != int(o.wave_troops or 0) else o
                new_fts.append(o)
            fast_track_by_raider[_vid] = new_fts
        if capped_notes:
            print("dead_farm: wave sizing " + " ".join(capped_notes[:40]), flush=True)
    except Exception as _exc:
        print(f"dead_farm: wave sizing skipped {type(_exc).__name__}: {_exc}", flush=True)

    # Compute single canonical owner village per target coord across all bot-managed lists
    # so moved targets and any pre-existing cross-village duplicates are cleanly deactivated
    # on non-owner villages (never left active on two villages at once).
    canonical_owner: dict[tuple[int, int], int] = {}
    _bs_checkpoint('dead_farm:For')
    for _c, _dest in rebalanced_to.items():
        canonical_owner[_c] = int(_dest)
    _bs_checkpoint('dead_farm:For')
    for _vid, _vp in per_village_plans.items():
        for _opt in list(_vp.tiered_allocations) + list(_vp.probe_allocations) + list(fast_track_by_raider.get(_vid, ())):
            _c = (int(_opt.target_x), int(_opt.target_y))
            canonical_owner.setdefault(_c, int(_vid))
    _bs_checkpoint('dead_farm:If')
    if effective_slots_by_village:
        _active_owners_by_coord: dict[tuple[int, int], list[tuple[int, int]]] = {}
        _coord_by_tvid = {int(t["village_id"]): (int(t["x"]), int(t["y"])) for t in all_targets}
        for _svid, _smap in effective_slots_by_village.items():
            for _tvid, _meta in (_smap or {}).items():
                if _meta.get("active") and _tvid in _coord_by_tvid:
                    _c = _coord_by_tvid[_tvid]
                    _rank = _managed_list_rank(_meta.get("list_name", ""), pending_list_name, failed_list_name)
                    _active_owners_by_coord.setdefault(_c, []).append((_rank, -int(_svid)))
        for _c, _owners in _active_owners_by_coord.items():
            if len(_owners) > 1 and _c not in canonical_owner:
                _best = max(_owners)
                canonical_owner[_c] = -_best[1]

    _coord_by_tvid_sync = {int(t["village_id"]): (int(t["x"]), int(t["y"])) for t in all_targets}
    _waiting_names_lc = {
        str(pending_list_name or "").strip().lower(),
        "auto-dead-waiting",
        "auto-dead-pending",
    }
    waiting_inactive_by_coord: dict[tuple[int, int], set[int]] = {}
    non_waiting_by_coord: dict[tuple[int, int], set[int]] = {}
    _bs_checkpoint('dead_farm:For')
    for _svid, _smap in (effective_slots_by_village or {}).items():
        for _tvid, _meta in (_smap or {}).items():
            _c = _coord_by_tvid_sync.get(int(_tvid))
            if _c is None:
                continue
            _lname_lc = str(_meta.get("list_name") or "").strip().lower()
            if (not bool(_meta.get("active"))) and _lname_lc in _waiting_names_lc:
                waiting_inactive_by_coord.setdefault(_c, set()).add(int(_svid))
            else:
                non_waiting_by_coord.setdefault(_c, set()).add(int(_svid))
    transfer_from_waiting_by_vid: dict[int, set[tuple[int, int]]] = {}

    sync_plans: dict[int, TieredSyncPlan] = {}
    _bs_checkpoint('dead_farm:For')
    for vid, vplan in per_village_plans.items():
        ft_opts = fast_track_by_raider.get(vid, [])
        combined_probes = list(vplan.probe_allocations) + ft_opts
        live_slots_here = (effective_slots_by_village or {}).get(vid, {}) or {}
        live_vids_here = set(live_slots_here.keys())
        live_active_vids = {int(tvid) for tvid, meta in live_slots_here.items() if meta.get("active")}
        relevant_ids = (
            {o.target_village_id for o in combined_probes}
            | {o.target_village_id for o in vplan.tiered_allocations}
            | set(vplan.unprofitable_village_ids)
            | (failed_by_raider.get(vid, set()) - excluded_vids)
            | (live_vids_here & excluded_vids)
            | live_active_vids
            # Inactive rows already sitting on this village's auto-dead-* lists must be reconciled
            # too: otherwise a row deactivated while its waves were in flight (deferred delete/move)
            # and not re-allocated stays off on a tier list forever.
            | live_vids_here
        )
        other_live_coords: set[tuple[int, int]] = set()
        for ovid, ocoords in managed_by_vid.items():
            if ovid != vid:
                other_live_coords.update(ocoords)
        transfer_from_waiting = {
            c
            for c in waiting_inactive_by_coord
            if canonical_owner.get(c) == vid
            and not (non_waiting_by_coord.get(c, set()) - {vid})
            and c not in external_coords
            and c not in managed_by_vid.get(vid, set())
        }
        transfer_from_waiting_by_vid[vid] = transfer_from_waiting
        # Rows moved here by surplus rebalance or waiting-list ownership transfer may still sit
        # (inactive) on their old village until this village actually adds them.
        other_managed = (
            other_live_coords
            - {c for c in rebalanced_coords if rebalanced_to.get(c) == vid}
            - transfer_from_waiting
        )
        # Rows moved away from this village or owned by another village must be deactivated here
        # (and only deleted once another village actually holds a live slot for the coordinate).
        # A same-village rebalance only switches the unit on the SAME village. It is not a
        # move away: treating it as one excluded the target from its own village's sync plan,
        # so absent lootable targets (live 11-Teuton-2C 19|41, 38|53, 8|52, -1|43) were never added.
        moved_away = {
            c for c in rebalanced_coords
            if rebalanced_from.get(c) == vid and rebalanced_to.get(c) != vid
        }
        deact_here = {c for c, owner in canonical_owner.items() if owner != vid} | moved_away
        sync_plans[vid] = build_tiered_sync_plan(
            db,
            server,
            allocations=vplan.tiered_allocations,
            probe_allocations=combined_probes,
            unprofitable_village_ids=vplan.unprofitable_village_ids,
            existing_list_names=lists_by_vid.get(vid, set()),
            existing_slots_by_vid=(
                effective_slots_by_village.get(vid, {}) if effective_slots_by_village is not None else None
            ),
            efficiency_buckets=buckets,
            pending_list_name=pending_list_name,
            probe_list_name=probe_list_name,
            failed_list_name=failed_list_name,
            target_village_ids=relevant_ids,
            excluded_coords=external_coords | other_managed | moved_away,
            deactivate_coords=deact_here,
            trust_live_slots=(live_slots_by_village is not None),
            excluded_village_ids=excluded_vids,
            delete_ineligible=True,
            other_village_live_coords=other_live_coords,
            troop_hysteresis_ratio=0.25,
        )

    _bs_checkpoint('dead_farm:3c. 先加但預設停用 qualified probetier rows that do not fit the vil')
    # 3c. 「先加但預設停用」: qualified probe/tier rows that do not fit the village surplus (home troops
    # minus the oasis burst reserve, as the send lane computes it) are still placed but kept inactive; rows that fit
    # are enabled, including waiting inactive qualified rows. failed/pending/own-alliance untouched.
    try:
        import math as _math
        from travian.modules.dead_farm_map import toroidal_distance as _dist
        from travian.modules.dead_farm_sync import apply_surplus_activation
        from travian.modules.farm_send import oasis_surplus_budget as _oasis_surplus_budget

        _surplus_budgets: dict[int, dict[str, int]] = {}
        _vill = {int(v.village_id): v for v in villages_list}
        _lists_by_id = {str(fl.get("id")): fl for fl in (live_farm_lists or [])}
        _rows_by_list2: dict[str, list] = {}
        for _sl in live_slots or []:
            _rows_by_list2.setdefault(str(_sl.get("list_id")), []).append(_sl)
        for _vid in list(sync_plans.keys()):
            _v = _vill.get(int(_vid))
            if _v is None or live_slots is None:
                continue
            _oasis_rows = []
            for _lid, _rows in _rows_by_list2.items():
                _fl = _lists_by_id.get(_lid) or {}
                _name = str(_fl.get("name") or "").strip().lower()
                if _name.startswith("auto-dead-"):
                    continue
                _sv = _fl.get("village_id")
                if _sv is None or int(_sv) != int(_vid):
                    continue
                if "oasis" not in _name and not _name.startswith("brick-iron"):
                    from travian.modules.farm_send import _list_kind_for_priority as _kind
                    if _kind(_fl, _rows) != "oasis":
                        continue
                for _sl in _rows:
                    _row = dict(_sl)
                    if not _row.get("distance") and _row.get("x") is not None:
                        _row["distance"] = _dist(_v.x, _v.y, int(_row["x"]), int(_row["y"]), map_radius=map_radius)
                    _oasis_rows.append(_row)
            # Same surplus the send lane uses (oasis_surplus_budget): protects recovering
            # closed-by-plan oasis lists and single-list steady oasis demand.
            _home = {str(u): int(c or 0) for u, c in (_v.available_troops or {}).items()}
            if not _home:
                continue
            from travian.modules.farm_rules import speed_inputs as _df_speed_inputs
            _fl_rules2 = ((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {}
            _plan_totals2 = _fl_rules2.get("plan_total") or {}
            _tot2 = getattr(_v, "roster_troops", None) or _plan_totals2.get(str(int(_vid))) or None
            _art2, _ts2 = _df_speed_inputs(_fl_rules2, str(int(_vid)), ts)
            _pend2 = int((_fl_rules2.get("open_pending") or {}).get(str(int(_vid))) or 0)
            _budget = _oasis_surplus_budget(
                _home,
                _oasis_rows,
                tribe=_v.tribe,
                total_owned=_tot2,
                world_speed=float(get_param(config, "dead_farm.world_speed")),
                artifact=_art2,
                ts_level=_ts2,
                open_pending=_pend2,
            )
            _cur_active: dict[int, bool] = {}
            for _tvid, _meta in ((effective_slots_by_village or {}).get(int(_vid), {}) or {}).items():
                _ln = str(_meta.get("list_name") or "").lower()
                if _ln.startswith("auto-dead-") and _ln not in (pending_list_name.lower(), failed_list_name.lower()):
                    _cur_active[int(_tvid)] = bool(_meta.get("active"))
            _new_plan, _log = apply_surplus_activation(
                sync_plans[_vid],
                budget=_budget,
                current_active=_cur_active,
                waiting_list_names={pending_list_name, failed_list_name, "auto-dead-pending", "auto-dead-failed"},
                excluded_village_ids=excluded_vids,
                waiting_list_name=pending_list_name,
                existing_list_names=lists_by_vid.get(int(_vid), set()),
                keep_active_village_ids=(
                    {int(_k) for _k, _vact in _cur_active.items() if _vact}
                    | (
                        {
                            int(o.target_village_id)
                            for o in (
                                list(per_village_plans[_vid].tiered_allocations)
                                + list(per_village_plans[_vid].probe_allocations)
                            )
                            if getattr(o, "haul_source", "") == "raid_history_full_upsize"
                        }
                        if int(_vid) in per_village_plans
                        else set()
                    )
                ),
            )
            _surplus_budgets[int(_vid)] = dict(_budget)
            sync_plans[_vid] = _new_plan
            _inactive = [t for t, _l, a, _r in _log if not a]
            print(
                f"dead_farm: surplus village={_vid} oasis_rows={len(_oasis_rows)} "
                f"budget={{{', '.join(f'{u}:{c}' for u, c in sorted(_budget.items()) if c)}}} "
                f"qualified={len(_log)} under_surplus_inactive={len(_inactive)}",
                flush=True,
            )
    except Exception as _exc:
        print(f"dead_farm: surplus activation skipped {type(_exc).__name__}: {_exc}", flush=True)

    # 3d. Player-wide troop lockout: any target that showed troops (scout defenders / scout wiped
    # out / red or yellow sword) locks ALL villages of its owner. Record incidents before the UI
    # sync so locked players' villages are never re-added or re-enabled in this cycle.
    player_locked_coords: set[tuple[int, int]] = set()
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.dead_farm_player_pause import (
            collect_troop_triggers,
            load_owner_index,
            locked_player_coords,
            record_trigger_incidents,
        )

        _pp_owners = load_owner_index(db, server)
        _pp_events = collect_troop_triggers(
            db, server, _pp_owners, farm_lists=live_farm_lists, slots=live_slots
        )
        record_trigger_incidents(db, server, _pp_events, own_player_ids=own_player_ids, now=ts)
        player_locked_coords = locked_player_coords(db, server, _pp_owners)
    except Exception as _pp_exc:
        print(f"dead_farm: player_pause pre-sync skipped {type(_pp_exc).__name__}: {_pp_exc}", flush=True)

    player_pause_blocked_sync: list[str] = []
    # 4c. Player-wide troop pause: switch off every active row of every village owned by a
    # troop-locked player across all non-oasis lists (auto-dead-* and manual), and send one
    # Telegram alert per incident.
    player_pause_summary: dict[str, Any] = {"skipped": True}
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.dead_farm_player_pause import run_player_troop_pause

        def _pp_reload_live():
            _lv = load_live_dead_farm_context(page, config, db, server)
            return _lv.get("farm_lists") or [], _lv.get("slots") or []

        _pp_lists = (after.get("farm_lists") if "after" in locals() and isinstance(after, dict) else None) or live_farm_lists
        _pp_slots = (after.get("slots") if "after" in locals() and isinstance(after, dict) else None) or live_slots
        player_pause_summary = run_player_troop_pause(
            page,
            db,
            server,
            farm_lists=_pp_lists,
            slots=_pp_slots,
            own_player_ids=own_player_ids,
            dry_run=effective_dry_run or page is None,
            now=ts,
            reload_live=_pp_reload_live if page is not None else None,
        )
        player_pause_summary["blocked_sync"] = list(player_pause_blocked_sync)
        print(
            f"dead_farm: player_pause triggers={player_pause_summary.get('triggers', 0)} "
            f"new_incidents={player_pause_summary.get('new_incidents', 0)} "
            f"locked_players={player_pause_summary.get('locked_players', 0)} "
            f"active_rows_found={player_pause_summary.get('active_rows_found', 0)} "
            f"paused={player_pause_summary.get('paused', 0)} "
            f"alerts_sent={player_pause_summary.get('alerts_sent', 0)} "
            f"alert_errors={player_pause_summary.get('alert_errors', 0)} "
            f"blocked_sync={len(player_pause_blocked_sync)} "
            f"errors={len(player_pause_summary.get('errors') or [])}",
            flush=True,
        )
        if player_pause_summary.get("paused_rows"):
            print("dead_farm: player_pause paused " + " ".join(player_pause_summary["paused_rows"][:40]), flush=True)
        if player_pause_blocked_sync:
            print("dead_farm: player_pause blocked_sync " + " ".join(player_pause_blocked_sync[:20]), flush=True)
        if player_pause_summary.get("errors"):
            print(f"dead_farm: player_pause errors {player_pause_summary['errors'][:6]}", flush=True)
    except Exception as _pp_exc:
        print(f"dead_farm: player_pause phase error {type(_pp_exc).__name__}: {_pp_exc}", flush=True)


    # 4b. Existing manual non-oasis farm-list optimization (ASI guard, sword lockout,
    # cross-list dedupe, zero-haul/cranny lockout, dynamic troop downsizing & gentle upsizing).
    manual_opt_summary: dict[str, Any] = {"skipped": True}
    _bs_checkpoint('dead_farm:Try')
    try:
        from travian.modules.farm_manager import is_finder_role as _df_is_finder_mopt
        if _df_is_finder_mopt():
            manual_opt_summary = {"skipped": True, "reason": "delegated_to_farm_manager", "ingested_raids": 0}
            print("dead_farm: manual_opt delegated to farm_manager", flush=True)
        elif bool(get_param(config, "dead_farm.optimize_manual_lists")) and page is not None:
            from travian.modules.manual_farm_optimizer import (
                apply_manual_optimization_plan,
                build_manual_optimization_plan,
                ingest_manual_slot_raids,
            )

            m_lists = (after.get("farm_lists") if "after" in locals() and isinstance(after, dict) else None) or live_farm_lists or []
            m_slots = (after.get("slots") if "after" in locals() and isinstance(after, dict) else None) or live_slots or []
            # farm.disabled_villages: never optimize (reopen / resize / delete) those villages' lists.
            from travian.modules.farm_rules import disabled_farm_list_ids as _disabled_list_ids
            _m_disabled = _disabled_list_ids(m_lists)
            if _m_disabled:
                m_lists = [fl for fl in m_lists if str(fl.get("id")) not in _m_disabled]
                m_slots = [sl for sl in m_slots if str(sl.get("list_id")) not in _m_disabled]
                print(f"dead_farm: manual_opt skip disabled-village lists={sorted(_m_disabled)}", flush=True)
            # Build coord -> snapshot & target lookups from SQLite
            snap_by_coord: dict[tuple[int, int], dict[str, Any]] = {}
            target_vid_by_coord: dict[tuple[int, int], int] = {}
            try:
                with db._connect() as _mconn:
                    _ld = _mconn.execute(
                        "SELECT MAX(snapshot_date) FROM village_snapshots WHERE server = ?",
                        (server,),
                    ).fetchone()[0]
                    if _ld:
                        for _sr in _mconn.execute(
                            "SELECT village_id, x, y, tribe_id, player_id, player_name, alliance_id, alliance_name, population "
                            "FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                            (server, _ld),
                        ):
                            _xy = (int(_sr["x"]), int(_sr["y"]))
                            snap_by_coord[_xy] = dict(_sr)
                            target_vid_by_coord[_xy] = int(_sr["village_id"])
            except Exception:
                pass
            _overlay_report_owners(db, server, snap_by_coord)
            tgt_by_coord = {(int(t["x"]), int(t["y"])): t for t in all_targets}
            for _xy, _t in tgt_by_coord.items():
                target_vid_by_coord.setdefault(_xy, int(_t["village_id"]))

            # Manual-list reports are written by the independent report_collector job.
            m_ingested = 0
            # Load raid metrics for all manual target village IDs
            m_tvids = set(target_vid_by_coord.values())
            for _sl in m_slots:
                if _sl.get("target_id"):
                    m_tvids.add(int(_sl["target_id"]))
            m_metrics = {
                int(_tvid): db.get_raid_metrics(server, int(_tvid), window_hours=max(haul_window, 168.0), now=ts)
                for _tvid in m_tvids
                if _tvid > 0
            }
            v_tribes = {int(v.village_id): int(v.tribe) for v in villages_list}
            v_pops = {int(v.village_id): float(v.population or 500.0) for v in villages_list}
            # Supplement village tribes from saved patrol config if any manual village wasn't in raid_villages
            _saved_v = (((config.get("automations") or {}).get("farm_list") or {}).get("patrol") or {}).get("villages") or {}
            for _rk, _rv in _saved_v.items():
                try:
                    _rvid = int(_rk)
                    if _rvid not in v_tribes and isinstance(_rv, dict) and _rv.get("tribe"):
                        v_tribes[_rvid] = int(_rv["tribe"])
                except (TypeError, ValueError):
                    pass

            v_coords = {int(v.village_id): (int(v.x), int(v.y)) for v in villages_list}
            # Supplement village coords from latest map snapshot for any non-raid_villages village (e.g. 00-1C, 21-2C)
            for _xy_s, _sr in snap_by_coord.items():
                try:
                    _sv_id = int(_sr["village_id"])
                    if _sv_id not in v_coords:
                        v_coords[_sv_id] = _xy_s
                except (TypeError, ValueError, KeyError):
                    pass

            # Build surplus troop budgets for ALL villages owning an optimizable manual list
            m_surplus_budgets: dict[int, dict[str, int]] = {
                int(_k): dict(_v) for _k, _v in (locals().get("_surplus_budgets") or {}).items()
            }
            # Supplement any village in villages_list that wasn't in sync_plans
            for _v in villages_list:
                if int(_v.village_id) not in m_surplus_budgets and _v.available_troops:
                    m_surplus_budgets[int(_v.village_id)] = {
                        str(u): max(0, int(c or 0)) for u, c in (_v.available_troops or {}).items()
                    }
            # Lazily read home troops for any extra village owning a manual list with disabled rows (e.g. 00-1C, 21-2C)
            _m_rows_by_lid: dict[int, list[dict]] = {}
            for _sl in m_slots:
                if _sl.get("list_id") is not None:
                    _m_rows_by_lid.setdefault(int(_sl["list_id"]), []).append(_sl)
            from travian.modules.manual_farm_optimizer import is_optimizable_manual_list as _m_is_opt2
            _extra_vids: set[int] = set()
            for _fl in m_lists:
                if _fl.get("id") is None or _fl.get("village_id") is None:
                    continue
                _lrows = _m_rows_by_lid.get(int(_fl["id"]), [])
                if _m_is_opt2(_fl, _lrows):
                    _svid = int(_fl["village_id"])
                    if _svid not in m_surplus_budgets:
                        _extra_vids.add(_svid)
            if _extra_vids and page is not None:
                try:
                    from travian.modules.patrol import _home_troops as _m_home_troops, learn_village as _m_open_form
                    from travian.modules.farm_rules import (
                        dead_farm_surplus_budget as _m_surplus_fn,
                        speed_inputs as _m_speed_inputs,
                    )
                    from travian.modules.farm_send import _list_kind_for_priority as _m_list_kind
                    _m_fl_rules = ((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {}
                    for _evid in sorted(_extra_vids):
                        try:
                            _eform = _m_open_form(page, _evid) or {}
                            _ehome = {str(u): int(c or 0) for u, c in (_m_home_troops(page) or {}).items() if int(c or 0) > 0}
                            if _eform.get("tribe") is not None and _evid not in v_tribes:
                                v_tribes[_evid] = int(_eform["tribe"])
                            _eoasis = [
                                _sl
                                for _fl in m_lists
                                if _fl.get("id") is not None
                                and _fl.get("village_id") is not None
                                and int(_fl["village_id"]) == _evid
                                and _m_list_kind(_fl, _m_rows_by_lid.get(int(_fl["id"]), [])) == "oasis"
                                for _sl in _m_rows_by_lid.get(int(_fl["id"]), [])
                            ]
                            if _eoasis and _ehome:
                                _eart, _ets = _m_speed_inputs(_m_fl_rules, str(_evid), ts)
                                _epend = int((_m_fl_rules.get("open_pending") or {}).get(str(_evid)) or 0)
                                _etot = (_m_fl_rules.get("plan_total") or {}).get(str(_evid))
                                m_surplus_budgets[_evid] = _m_surplus_fn(
                                    _ehome,
                                    _eoasis,
                                    tribe=int(v_tribes.get(_evid) or 1),
                                    total_owned=_etot,
                                    world_speed=float(get_param(config, "dead_farm.world_speed") or 1.0),
                                    artifact=_eart,
                                    ts_level=_ets,
                                    open_pending=_epend,
                                )
                            else:
                                m_surplus_budgets[_evid] = _ehome
                            try:
                                from urllib.parse import urljoin as _euj
                                from travian.modules.patrol import _goto as _epg
                                _epg(page, _euj(page.url, f"/dorf1.php?newdid={int(_evid)}"))
                                page.wait_for_timeout(400)
                                _etotals = _read_village_total_troops(page)
                            except Exception:
                                _etotals = {}
                            if _etotals:
                                _emem = _load_roster_memory()
                                _update_roster_memory(_emem, int(_evid), _etotals)
                                _save_roster_memory(_emem)
                        except Exception as _eexc:
                            print(f"dead_farm: manual_opt extra village {_evid} troop read skipped: {_eexc}", flush=True)
                except Exception as _eexc2:
                    print(f"dead_farm: manual_opt extra villages skipped: {_eexc2}", flush=True)

            # Query latest completed catapult timestamp per target_village_id for cleared-sword reopen check
            m_cata_done: dict[int, float] = {}
            try:
                with db._connect() as _cconn:
                    for _cr in _cconn.execute(
                        "SELECT target_village_id, MAX(updated_at) AS done_at "
                        "FROM catapult_missions "
                        "WHERE server = ? AND (status IN ('destroyed', 'damaged', 'completed', 'done') OR result_level = 0) "
                        "GROUP BY target_village_id",
                        (server,),
                    ):
                        if _cr["target_village_id"] is not None and _cr["done_at"] is not None:
                            m_cata_done[int(_cr["target_village_id"])] = float(_cr["done_at"])
            except Exception:
                pass

            # Active troop-locked players & coords
            m_locked_pids: set[int] = set()
            m_locked_xy: set[tuple[int, int]] = set(player_locked_coords)
            try:
                from travian.modules.dead_farm_player_pause import active_player_locks as _m_locks
                m_locked_pids = {int(p) for p in _m_locks(db, server)} - {int(p) for p in own_player_ids}
            except Exception:
                pass

            m_owned = {}
            _live_snap = (live or {}).get("troop_snapshot") if isinstance(live, dict) else None
            if _live_snap is not None and getattr(_live_snap, "total", None):
                for _svid, _stot in _live_snap.total.items():
                    _clean = {str(u): max(0, int(c or 0)) for u, c in (_stot or {}).items() if int(c or 0) > 0}
                    if _clean:
                        m_owned[int(_svid)] = _clean
            for _ov in villages_list or []:
                _rost = getattr(_ov, "roster_troops", None) or {}
                if _rost and int(_ov.village_id) not in m_owned:
                    m_owned[int(_ov.village_id)] = {str(u): max(0, int(c or 0)) for u, c in _rost.items()}
            from travian.modules import troop_ledger as _manual_ledger
            m_tribes = dict(v_tribes or {})
            with _manual_ledger.connect() as _mc:
                _manual_vids = [int(r[0]) for r in _mc.execute("SELECT village_id FROM village_snapshots")]
            for _mv in _manual_vids:
                _ms = _manual_ledger.village_supply(_mv)
                if not _ms or time.time() - float(_ms.get("fetched_at") or 0) > 1800:
                    continue
                _ma = _ms.get("allocation") or {}
                _mb = _ma.get("non_oasis_budget")
                _total = _manual_ledger.clean(_ms.get("total"))
                if _total:
                    m_owned[_mv] = {
                        u: min(n, int(_mb.get(u, n))) if isinstance(_mb, dict) else n
                        for u, n in _total.items()
                    }
                    m_owned[_mv] = {u: n for u, n in m_owned[_mv].items() if n > 0}
                if _ms.get("tribe"):
                    m_tribes[_mv] = int(_ms["tribe"])
            m_plan = build_manual_optimization_plan(
                m_lists,
                m_slots,
                village_owned_troops=m_owned,
                village_tribes=m_tribes,
                village_pops=v_pops,
                village_coords=v_coords,
                village_surplus_budgets=m_surplus_budgets,
                snapshot_by_coord=snap_by_coord,
                target_by_coord=tgt_by_coord,
                raid_metrics_by_vid=m_metrics,
                store=db,
                server=server,
                own_alliance_ids=own_alliance_ids,
                own_player_ids=own_player_ids,
                locked_player_ids=m_locked_pids,
                locked_coords=m_locked_xy,
                excluded_alliances=excl_alliances,
                excluded_players=excl_players,
                catapult_completed_at_by_vid=m_cata_done,
                sword_reopen_holds=((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {},
                map_radius=map_radius,
            )
            _cap_acts = [
                f"{a.x}|{a.y}:{a.unit}{a.from_troops}->{a.to_troops}"
                for a in m_plan.actions
                if a.reason == "cap_to_affordable"
            ]
            print(
                f"dead_farm: manual_opt cap_to_affordable planned={_cap_acts} "
                f"budget_7739={m_surplus_budgets.get(7739)}",
                flush=True,
            )
            _up_acts = [
                f"{a.x}|{a.y}:{a.unit}{a.from_troops}->{a.to_troops}"
                for a in m_plan.actions
                if a.reason == "upsize_lootable_carry"
            ]
            if _up_acts:
                print(f"dead_farm: manual_opt upsize_lootable_carry planned={_up_acts}", flush=True)

            m_max_acts = int(get_param(config, "dead_farm.manual_max_actions_per_cycle") or 150)
            from travian.modules.farm_list_ui import format_ui_timing as _fmt_ui_t, reset_ui_timing as _rst_ui_t
            _rst_ui_t()
            manual_opt_summary = apply_manual_optimization_plan(
                page,
                m_plan,
                farm_lists=m_lists,
                slots=m_slots,
                dry_run=effective_dry_run,
                max_actions=m_max_acts,
                max_seconds=300.0,
            )
            _cleared_reopened = list(manual_opt_summary.get("cleared_sword_reopened") or [])
            if _cleared_reopened and not effective_dry_run:
                try:
                    from travian.modules.farm_rules import normalize_rules as _norm_rules, record_bot_sword_reopens as _rec_reopens
                    from travian.store import update as _store_update

                    def _persist_cleared_reopens(data):
                        _fl = data.setdefault("automations", {}).setdefault("farm_list", {})
                        _rules = _norm_rules(_fl.get("rules"))
                        _rec_reopens(_rules, _cleared_reopened, ts)
                        _fl["rules"] = _rules

                    _store_update(_persist_cleared_reopens)
                    print(
                        f"dead_farm: recorded {len(_cleared_reopened)} cleared_sword_reopen hold(s) in farm_list rules",
                        flush=True,
                    )
                except Exception as _re_exc:
                    print(f"dead_farm: failed to record cleared_sword_reopen holds: {_re_exc}", flush=True)
            manual_opt_summary["ingested_raids"] = m_ingested
            print(
                f"dead_farm: manual_opt lists={manual_opt_summary.get('lists_inspected', 0)} "
                f"active={manual_opt_summary.get('active_rows_inspected', 0)} "
                f"planned={manual_opt_summary.get('planned', 0)} "
                f"deactivated={manual_opt_summary.get('deactivated', 0)} "
                f"deleted={manual_opt_summary.get('deleted', 0)} "
                f"activated={manual_opt_summary.get('activated', 0)} "
                f"downsized={manual_opt_summary.get('downsized', 0)} "
                f"upsized={manual_opt_summary.get('upsized', 0)} "
                f"troops_saved={manual_opt_summary.get('troops_saved', 0)} "
                f"by_reason={manual_opt_summary.get('by_reason', {})} "
                f"errors={len(manual_opt_summary.get('errors') or [])} "
                f"ui_timing=({_fmt_ui_t()})",
                flush=True,
            )
            _m_errs = manual_opt_summary.get('errors') or []
            if _m_errs:
                _m_kinds: dict[str, int] = {}
                for _e in _m_errs:
                    _k = str(_e).rsplit(':', 1)[-1]
                    _m_kinds[_k] = _m_kinds.get(_k, 0) + 1
                print(
                    f"dead_farm: manual_opt error_kinds={_m_kinds} samples={_m_errs[:6]}",
                    flush=True,
                )
    except Exception as _mexc:
        print(f"dead_farm: manual_opt phase error {type(_mexc).__name__}: {_mexc}", flush=True)


    _bs_checkpoint('dead_farm:If')
    if page is not None and not effective_dry_run and (
        int(player_pause_summary.get("paused") or 0) > 0
        or int(manual_opt_summary.get("deactivated") or 0) > 0
        or int(manual_opt_summary.get("deleted") or 0) > 0
        or int(manual_opt_summary.get("activated") or 0) > 0
    ):
        for _rl_try in range(2):
            try:
                if _rl_try > 0:
                    from travian.modules.farm_list import open_farm_lists as _rl_open
                    page.wait_for_timeout(2000)
                    _rl_open(page, fresh=True)
                _post_safety = load_live_dead_farm_context(page, config, db, server)
                live_farm_lists = _post_safety.get("farm_lists") or live_farm_lists
                live_slots = _post_safety.get("slots") or live_slots
                break
            except Exception as _rl_exc:
                if _rl_try == 1:
                    print(f"dead_farm: post-safety reload skipped {type(_rl_exc).__name__}: {_rl_exc}", flush=True)

    _bs_checkpoint('dead_farm:Step A fix reconcile targets deleted from the latest map.sql')
    # Step A fix: reconcile targets deleted from the latest map.sql before planning absent adds.
    try:
        _s_dates = db.snapshot_dates(server)
        if _s_dates:
            with db._connect() as _mconn:
                _latest_coords = {
                    (int(_mr[0]), int(_mr[1]))
                    for _mr in _mconn.execute(
                        "SELECT x, y FROM village_snapshots WHERE server = ? AND snapshot_date = ?",
                        (server, _s_dates[-1]),
                    ).fetchall()
                }
            if _latest_coords:
                _pruned_missing = []
                for _mt in all_targets:
                    if str(_mt.get("state") or "") == "excluded" or str(_mt.get("fail_reason") or "") == "target_missing":
                        continue
                    _mxy = (int(_mt["x"]), int(_mt["y"]))
                    if _mxy not in _latest_coords:
                        db.update_target(
                            server, int(_mt["village_id"]), state="excluded", fail_reason="target_missing"
                        )
                        _mt["state"] = "excluded"
                        _mt["fail_reason"] = "target_missing"
                        _pruned_missing.append(f"{_mxy[0]}|{_mxy[1]}")
                if _pruned_missing:
                    print(f"dead_farm: pruned {len(_pruned_missing)} missing-map targets={_pruned_missing[:12]}", flush=True)
    except Exception as _pr_exc:
        print(f"dead_farm: missing-map prune skipped {type(_pr_exc).__name__}: {_pr_exc}", flush=True)

    _bs_checkpoint('dead_farm:Scouted lootable targets that the allocator never placed sta')
    # Scouted lootable targets that the allocator never placed stay absent forever, because
    # sync only considers allocated or already-listed targets. Add those absent eligible
    # targets to the nearest raid village probe list before UI sync.
    try:
        from travian.modules.dead_farm_map import toroidal_distance as _abs_dist
        from travian.modules.dead_farm_sync import TieredSlotAction as _AbsAct, TieredSyncPlan as _AbsPlan
        from travian.modules.farm_disposition import _lootable_of as _abs_loot
        _present = set(all_existing_coords or set())
        _allocated = set()
        for _vp in per_village_plans.values():
            for _o in list(_vp.probe_allocations) + list(_vp.tiered_allocations):
                _allocated.add(int(_o.target_village_id))
        _raiders = [v for v in villages_list if int(v.village_id) in per_village_plans]
        _added_absent = []
        for _t in all_targets:
            _tvid = int(_t["village_id"])
            _xy = (int(_t["x"]), int(_t["y"]))
            if _xy in _present:
                continue
            # Allocated-but-absent targets still need an add: surplus rebalance can count
            # them while the UI never writes the row.
            # Stale-intel requeues move lootable absent targets to scout_def_queued.
            # They still need a farm-list row; do not drop them from absent adds.
            if str(_t.get("state") or "") not in ("scouted_ready", "scout_def_queued", "scout_res_queued"):
                continue
            if _t.get("has_defenders") not in (0, False):
                continue
            if _abs_loot(_t) <= 0:
                continue
            _an = str(_t.get("alliance_name") or "").strip().upper()
            if _an == "ASI":
                continue
            if _tvid in excluded_vids or _xy in player_locked_coords:
                continue
            from travian.modules.target_admission import candidate_decision
            if candidate_decision(_t, "add").blocked:
                continue
            if int(_t.get("inactive_days") or 0) < int(inactive_days):
                continue
            if int(_t.get("population") or 0) < int(min_pop):
                continue
            _best = None
            for _v in _raiders:
                _d = _abs_dist(_v.x, _v.y, _xy[0], _xy[1], map_radius=map_radius)
                if _d > float(max_distance):
                    continue
                if _best is None or _d < _best[0]:
                    _best = (_d, _v)
            if _best is None:
                continue
            _src = _best[1]
            _unit = None
            _avail = _src.available_troops or {}
            for _u, _c in sorted(_avail.items(), key=lambda kv: -int(kv[1] or 0)):
                if int(_c or 0) > 0 and str(_u) in ("t1", "t2", "t3", "t4", "t5", "t6"):
                    _unit = str(_u)
                    break
            _vid = int(_src.village_id)
            if _unit is None:
                from travian.modules import troop_gateway, troop_ledger
                _chosen = troop_gateway.normalize({}, troop_ledger.village_supply(_vid), single=True)
                _unit = next(iter(_chosen), None)
            if _unit is None:
                continue
            _plan = sync_plans.get(_vid)
            if _plan is None:
                continue
            _act = _AbsAct(
                action="add",
                village_id=_tvid,
                x=_xy[0],
                y=_xy[1],
                from_list=None,
                to_list=probe_list_name,
                unit=_unit,
                troops=2,
                active=True,
                efficiency_ratio=None,
                reason="absent_lootable_add",
            )
            sync_plans[_vid] = _AbsPlan(
                lists_to_create=list(_plan.lists_to_create),
                actions=[_act] + list(_plan.actions),
            )
            _added_absent.append(f"{_xy[0]}|{_xy[1]}->{_src.name}")
        if _added_absent:
            print(f"dead_farm: absent lootable adds planned={_added_absent}", flush=True)
        # Demolished lootable rows parked inactive on waiting (live 36|78) must be
        # moved back to the probe list and opened. They are present, so absent-add skips them.
        _reopened_waiting = []
        _waiting_names = {str(pending_list_name).strip().lower(), "auto-dead-waiting", "auto-dead-pending"}
        _slot_by_xy = {}
        for _sl in live_slots or []:
            if _sl.get("x") is None or _sl.get("y") is None:
                continue
            _slot_by_xy.setdefault((int(_sl["x"]), int(_sl["y"])), []).append(_sl)
        _list_name_by_id = {
            int(fl["id"]): str(fl.get("name") or "").strip()
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None
        }
        _list_vid_by_id = {
            int(fl["id"]): int(fl["village_id"])
            for fl in (live_farm_lists or [])
            if fl.get("id") is not None and fl.get("village_id") is not None
        }
        for _t in all_targets:
            if str(_t.get("state") or "") != "scouted_ready":
                continue
            if _t.get("has_defenders") not in (0, False):
                continue
            if _abs_loot(_t) <= 0:
                continue
            if int(_t.get("wall_level") or 0) > 0 or int(_t.get("residence_level") or 0) > 0 or int(_t.get("palace_level") or 0) > 0:
                continue
            _xy = (int(_t["x"]), int(_t["y"]))
            _rows = _slot_by_xy.get(_xy) or []
            if len(_rows) != 1:
                if _xy == (36, 78):
                    print(f"dead_farm: reopen 36|78 skipped rows={len(_rows)}", flush=True)
                continue
            _sl = _rows[0]
            _lid = _sl.get("list_id")
            if _lid is None:
                continue
            _lname = str(_sl.get("list_name") or _list_name_by_id.get(int(_lid), "")).strip()
            if _lname.lower() not in _waiting_names or bool(_sl.get("active")):
                if _xy == (36, 78):
                    print(f"dead_farm: reopen 36|78 skipped list={_lname} active={_sl.get('active')}", flush=True)
                continue
            _owner = _sl.get("village_id")
            if _owner is None:
                _owner = _list_vid_by_id.get(int(_lid))
            if _owner is None or int(_owner) not in sync_plans:
                continue
            from travian.modules import troop_gateway as _rg, troop_ledger as _rl
            _reopen_troops = _rg.normalize(_sl.get("troops") or {}, _rl.village_supply(int(_owner)), single=True)
            if not _reopen_troops:
                continue
            _reopen_unit = next(iter(_reopen_troops))
            _plan = sync_plans[int(_owner)]
            _act = _AbsAct(
                action="move",
                village_id=int(_t["village_id"]),
                x=_xy[0],
                y=_xy[1],
                from_list=_lname,
                to_list=probe_list_name,
                unit=_reopen_unit,
                troops=sum(_reopen_troops.values()) if len(_reopen_troops) == 1 else 2,
                active=True,
                efficiency_ratio=None,
                reason="reopen_demolished_waiting",
            )
            sync_plans[int(_owner)] = _AbsPlan(
                lists_to_create=list(_plan.lists_to_create),
                actions=[_act] + list(_plan.actions),
            )
            _reopened_waiting.append(f"{_xy[0]}|{_xy[1]}")
        if _reopened_waiting:
            print("dead_farm: reopen demolished waiting " + ",".join(_reopened_waiting), flush=True)
    except Exception as _abs_exc:
        print(f"dead_farm: absent lootable add planning skipped {type(_abs_exc).__name__}: {_abs_exc}", flush=True)

    _bs_checkpoint('dead_farm:Planned absent adds were prepended to sync plans but never a')
    # Planned absent adds were prepended to sync plans but never attempted: no
    # "absent add" skip/defer/error line was written, and the targets stayed absent.
    # Apply those adds directly, and move demolished waiting rows such as 36|78 out.
    if page is not None and not effective_dry_run:
        try:
            from travian.modules.observation_scout import _resources as _dir_res, lootable_above_cranny as _dir_loot
            _probe = str(probe_list_name or "auto-dead-probe").strip()
            _lists_now = list(live_farm_lists or [])
            _slots_now = list(live_slots or [])
            _present_now = set()
            _waiting_rows = {}
            _lid_name = {}
            _lid_vid = {}
            for _fl in _lists_now:
                if _fl.get("id") is None:
                    continue
                _lid_name[int(_fl["id"])] = str(_fl.get("name") or "").strip()
                if _fl.get("village_id") is not None:
                    _lid_vid[int(_fl["id"])] = int(_fl["village_id"])
            for _sl in _slots_now:
                if _sl.get("x") is None or _sl.get("y") is None:
                    continue
                _xy = (int(_sl["x"]), int(_sl["y"]))
                _present_now.add(_xy)
                _lid = _sl.get("list_id")
                _nm = str(_sl.get("list_name") or _lid_name.get(int(_lid), "") if _lid is not None else "").strip().lower()
                if "waiting" in _nm or "pending" in _nm:
                    _waiting_rows.setdefault(_xy, []).append(_sl)
            _probe_lid = {}
            for _fl in _lists_now:
                if str(_fl.get("name") or "").strip() == "auto-dead-pending" and _fl.get("village_id") is not None and _fl.get("id") is not None:
                    _probe_lid[int(_fl["village_id"])] = int(_fl["id"])
            _raiders_now = [v for v in villages_list if int(v.village_id) in _probe_lid]
            from travian.modules.farm_list import open_farm_lists as _dir_open_fl
            _dir_open_fl(page, fresh=False)
            _direct_added = []
            _direct_failed = []
            for _t in all_targets:
                if str(_t.get("state") or "") in ("excluded",) or str(_t.get("fail_reason") or "") == "target_missing":
                    continue
                if str(_t.get("state") or "") not in ("scouted_ready", "scout_def_queued", "scout_res_queued"):
                    continue
                if _t.get("has_defenders") not in (0, False):
                    continue
                _xy = (int(_t["x"]), int(_t["y"]))
                if _xy in _present_now:
                    continue
                if (_dir_loot(_dir_res(_t)) or 0) <= 0:
                    continue
                if str(_t.get("alliance_name") or "").strip().upper() == "ASI":
                    continue
                from travian.modules.target_admission import candidate_decision
                if candidate_decision(_t, "add").blocked:
                    continue
                _best = None
                for _v in _raiders_now:
                    from travian.modules.dead_farm_map import toroidal_distance as _dd
                    _d = _dd(_v.x, _v.y, _xy[0], _xy[1], map_radius=map_radius)
                    if _d > float(max_distance):
                        continue
                    if _best is None or _d < _best[0]:
                        _best = (_d, _v)
                if _best is None:
                    continue
                _src = _best[1]
                _lid = _probe_lid.get(int(_src.village_id))
                if _lid is None:
                    continue
                _unit = None
                for _u, _c in sorted((_src.roster_troops or _src.available_troops or {}).items(), key=lambda kv: -int(kv[1] or 0)):
                    if int(_c or 0) > 0 and str(_u) in ("t1", "t2", "t3", "t4", "t5", "t6"):
                        _unit = str(_u)
                        break
                if _unit is None:
                    from travian.modules import troop_gateway, troop_ledger
                    _chosen = troop_gateway.normalize(
                        {}, troop_ledger.village_supply(int(_src.village_id)), single=True)
                    _unit = next(iter(_chosen), None)
                if _unit is None:
                    continue
                ok = _add_slot_to_managed_list_ui(
                    page, _lid, "auto-dead-pending", x=_xy[0], y=_xy[1], unit=_unit, troops=2, active=False,
                )
                if ok:
                    _present_now.add(_xy)
                    _direct_added.append(f"{_xy[0]}|{_xy[1]}->{_src.name}")
                else:
                    _direct_failed.append(f"{_xy[0]}|{_xy[1]}")
            if _direct_added or _direct_failed:
                print(f"dead_farm: direct absent adds added={_direct_added} failed={_direct_failed}", flush=True)

            from travian.modules.farm_manager import is_finder_role as _df_is_finder_3678
            _slw = None if _df_is_finder_3678() else (_waiting_rows.get((36, 78)) or [None])[0]
            from travian.modules.target_admission import write_decision
            _move_3678 = write_decision(page, 36, 78, operation="move") if _slw is not None else None
            if _move_3678 is not None and _move_3678.blocked:
                print("dead_farm: 36|78 kept out of active lists by admission policy", flush=True)
            elif _slw is not None and not _slw.get("active") and int(_slw.get("running") or _slw.get("running_attacks") or 0) == 0:
                _from_lid = int(_slw["list_id"])
                _from_name = _lid_name.get(_from_lid, "auto-dead-waiting")
                _owner = _slw.get("village_id") or _lid_vid.get(_from_lid)
                _to_lid = _probe_lid.get(int(_owner)) if _owner is not None else None
                from travian.modules import troop_gateway as _wg, troop_ledger as _wl
                _move_troops = {}
                if _to_lid and _owner is not None:
                    _move_supply = _wl.village_supply(int(_owner))
                    _move_troops = _wg.normalize(_slw.get("troops") or {}, _move_supply, _probe, single=True)
                if _to_lid and _slw.get("slot_id") is not None and _move_troops:
                    _move_unit = next(iter(_move_troops))
                    _add = _add_slot_to_managed_list_ui(
                        page, _to_lid, _probe, x=36, y=78, unit=_move_unit, troops=int(_move_troops[_move_unit]), active=True,
                    )
                    _del = False
                    if _add:
                        _del = _delete_slot_from_managed_list_ui(page, _from_lid, _slw["slot_id"], _from_name)
                    print(f"dead_farm: move 36|78 waiting -> {_probe} added={_add} deleted={_del}", flush=True)
        except Exception as _dir_exc:
            print(f"dead_farm: direct absent add failed {type(_dir_exc).__name__}: {_dir_exc}", flush=True)


    # 4. Apply tiered sync plans to bot-managed auto-dead-* lists (never touches non-auto-dead-* lists).
    # Pass 4a: execute all deactivate actions across all villages FIRST so moved/duplicate rows
    # are deactivated on the old village before being added on the new village.
    ui_sync_results: dict[int, dict[str, Any]] = {}
    _bs_checkpoint('dead_farm:If')
    if page is not None and not effective_dry_run:
        from travian.modules.dead_farm_sync import TieredSyncPlan as _TieredSyncPlan

        from travian.modules.farm_manager import is_finder_role as _df_is_finder_sync
        _finder_only_pending = _df_is_finder_sync()
        deferred_transfer_deletes: dict[int, list] = {}
        for vid, splan in ([] if _finder_only_pending else sync_plans.items()):
            deact_actions = []
            for a in splan.actions:
                if a.action == "delete" and a.reason == "moved_or_duplicate_on_other_village":
                    deferred_transfer_deletes.setdefault(vid, []).append(a)
                elif a.action in ("deactivate", "delete"):
                    deact_actions.append(a)
            if not deact_actions:
                continue
            try:
                dres = apply_tiered_sync_plan(
                    page,
                    vid,
                    _TieredSyncPlan(lists_to_create=[], actions=deact_actions),
                    farm_lists=live_farm_lists,
                    slots=live_slots,
                    global_existing_coords=all_existing_coords,
                    dry_run=effective_dry_run,
                    max_actions=SYNC_DELETE_MAX_ACTIONS_PER_VILLAGE,
                    max_seconds=SYNC_DELETE_MAX_SECONDS_PER_VILLAGE,
                    store=db,
                    server=server,
                )
                ui_sync_results[vid] = dres
            except Exception as _sync_exc:
                print(f"dead_farm: sync pass4a error village={vid} {type(_sync_exc).__name__}: {_sync_exc}", flush=True)
                ui_sync_results[vid] = {"errors": [f"pass4a:{type(_sync_exc).__name__}:{_sync_exc}"]}

        # Troop-count corrections (e.g. shrinking an inflated unproven probe) go BEFORE adds/moves:
        # adds are slow UI dialogs and used to exhaust the per-village action/time budget first,
        # so an existing auto-dead-probe row kept 25 t4 although wave sizing planned 5
        # (live 02 auto-dead-probe -108|-32, ui_added=8..10 every cycle).
        # Record an explicit exclusion reason for truly unprofitable targets that have no live
        # game row (so delete_ineligible=True never leaves invisible scouted_ready rows with fail_reason=None).
        _live_vid_set: set[int] = set()
        for _smap in (effective_slots_by_village or {}).values():
            _live_vid_set.update(int(_k) for _k in (_smap or {}).keys())
        _target_by_vid_sync = {int(t["village_id"]): t for t in all_targets}
        _unprof_recorded = 0
        for _vid, _vp in per_village_plans.items():
            for _uvid in _vp.unprofitable_village_ids:
                _uvid_i = int(_uvid)
                if _uvid_i in _live_vid_set or _uvid_i in excluded_vids or _uvid_i in sword_locked or _uvid_i in zero_haul_locked:
                    continue
                _ut = _target_by_vid_sync.get(_uvid_i)
                if _ut is None or str(_ut.get("state") or "") != "scouted_ready":
                    continue
                if (int(_ut["x"]), int(_ut["y"])) in observation_coords:
                    continue
                db.update_target(
                    server,
                    _uvid_i,
                    state="paused_unprofitable",
                    farm_list_name="",
                    slot_active=0,
                    fail_reason="unprofitable_below_crop_upkeep",
                    updated_at=ts,
                )
                _unprof_recorded += 1
        if _unprof_recorded:
            print(f"dead_farm: recorded paused_unprofitable reason for {_unprof_recorded} absent targets", flush=True)

        # Keep troop-count correction priority map at this scope (reused by fair ordering below).
        _action_prio = {"update_troops": 0, "move": 1, "add": 2, "noop": 9}
        # Fair per-village ordering: inactive reopens -> full-bag upsizes -> reserved add/move ->
        # routine troop tweaks -> remaining add/move, so routine edits cannot starve onboarding or upsizes.
        for vid, splan in sync_plans.items():
            rest_actions = [a for a in splan.actions if a.action not in ("deactivate", "delete")]
            _vp_here = per_village_plans.get(vid)
            _full_upsize_vids = {
                int(o.target_village_id)
                for o in (list(_vp_here.tiered_allocations) + list(_vp_here.probe_allocations))
                if getattr(o, "haul_source", "") == "raid_history_full_upsize"
            } if _vp_here is not None else set()
            rest_actions = _order_sync_actions_fairly(
                rest_actions,
                live_slots_here=(effective_slots_by_village or {}).get(int(vid), {}) or {},
                full_upsize_vids=_full_upsize_vids,
                absent_vids=set(_target_by_vid_sync.keys()) - _live_vid_set,
                waiting_transfer_coords=transfer_from_waiting_by_vid.get(vid, set()),
                reserved_add_move=120,
            )
            try:
                _here = (effective_slots_by_village or {}).get(vid, {}) or {}
                _off = [
                    f"{a.action}:{a.from_list}->{a.to_list} {a.x}|{a.y} {a.unit}{a.troops} active={a.active} {a.reason}"
                    for a in rest_actions
                    if (_here.get(int(a.village_id)) or {}).get("active") is False
                ]
                if _off:
                    print(f"dead_farm: sync plan for inactive rows village={vid}: " + "; ".join(_off[:30]), flush=True)
            except Exception as _off_exc:
                print(f"dead_farm: inactive plan log failed {_off_exc}", flush=True)
            if player_locked_coords:
                from travian.modules.dead_farm_player_pause import filter_locked_sync_actions

                rest_actions, _pp_blocked = filter_locked_sync_actions(rest_actions, player_locked_coords)
                player_pause_blocked_sync.extend(_pp_blocked)
            if not splan.lists_to_create and not any(a.action != "noop" for a in rest_actions):
                continue
            try:
                rres = apply_tiered_sync_plan(
                    page,
                    vid,
                    _TieredSyncPlan(lists_to_create=splan.lists_to_create, actions=rest_actions),
                    farm_lists=live_farm_lists,
                    slots=live_slots,
                    global_existing_coords=(
                        all_existing_coords
                        - {
                            c for c in rebalanced_coords
                            if rebalanced_to.get(c) == vid
                            and c not in external_coords
                            and c not in managed_by_vid.get(vid, set())
                        }
                        - transfer_from_waiting_by_vid.get(vid, set())
                    ),
                    dry_run=effective_dry_run,
                    max_actions=150,
                    max_seconds=150.0,
                    store=db,
                    server=server,
                    preserve_order=True,
                )
            except Exception as _sync_exc:
                print(f"dead_farm: sync pass4b error village={vid} {type(_sync_exc).__name__}: {_sync_exc}", flush=True)
                rres = {"errors": [f"pass4b:{type(_sync_exc).__name__}:{_sync_exc}"]}
            prev = ui_sync_results.get(vid)
            if prev:
                prev["created_lists"] = list(prev.get("created_lists") or []) + list(rres.get("created_lists") or [])
                prev["added"] = int(prev.get("added", 0)) + int(rres.get("added", 0))
                prev["added_coords"] = list(prev.get("added_coords") or []) + list(rres.get("added_coords") or [])
                prev["deactivated"] = int(prev.get("deactivated", 0)) + int(rres.get("deactivated", 0))
                prev["deleted"] = int(prev.get("deleted", 0)) + int(rres.get("deleted", 0))
                prev["updated"] = int(prev.get("updated", 0)) + int(rres.get("updated", 0))
                prev["deferred_budget"] = int(prev.get("deferred_budget", 0)) + int(rres.get("deferred_budget", 0))
                prev["errors"] = list(prev.get("errors") or []) + list(rres.get("errors") or [])
            else:
                ui_sync_results[vid] = rres

        # Pass 4c: execute deferred cross-village transfer deletes ONLY for coords verified added
        # on another village in Pass 4b (or already present on another village), preventing target loss.
        _verified_added_coords: set[tuple[int, int]] = set()
        for _dv_res in ui_sync_results.values():
            for _ac in _dv_res.get("added_coords") or []:
                _verified_added_coords.add((int(_ac[0]), int(_ac[1])))
        for _tvid, _tdels in ([] if _finder_only_pending else deferred_transfer_deletes.items()):
            _safe_dels = [
                a for a in _tdels
                if (int(a.x), int(a.y)) in _verified_added_coords
                or any(
                    _ov != _tvid and (int(a.x), int(a.y)) in _oc
                    for _ov, _oc in managed_by_vid.items()
                )
            ]
            if not _safe_dels:
                continue
            try:
                _tres = apply_tiered_sync_plan(
                    page,
                    _tvid,
                    _TieredSyncPlan(lists_to_create=[], actions=_safe_dels),
                    farm_lists=live_farm_lists,
                    slots=live_slots,
                    global_existing_coords=all_existing_coords,
                    dry_run=effective_dry_run,
                    max_actions=SYNC_DELETE_MAX_ACTIONS_PER_VILLAGE,
                    max_seconds=SYNC_DELETE_MAX_SECONDS_PER_VILLAGE,
                    store=db,
                    server=server,
                )
                _prev_t = ui_sync_results.get(_tvid)
                if _prev_t:
                    _prev_t["deleted"] = int(_prev_t.get("deleted", 0)) + int(_tres.get("deleted", 0))
                    _prev_t["deactivated"] = int(_prev_t.get("deactivated", 0)) + int(_tres.get("deactivated", 0))
                    _prev_t["errors"] = list(_prev_t.get("errors") or []) + list(_tres.get("errors") or [])
                else:
                    ui_sync_results[_tvid] = _tres
            except Exception as _t_exc:
                print(f"dead_farm: sync pass4c error village={_tvid} {type(_t_exc).__name__}: {_t_exc}", flush=True)

                # Immediately remove old inactive waiting-list copies ONLY for coords that a destination
        # village successfully added in Pass 4b (zero drop risk if an add was deferred or failed).
        _added_owner_by_coord: dict[tuple[int, int], int] = {}
        for _dv, _dv_res in ui_sync_results.items():
            for _ac in _dv_res.get("added_coords") or []:
                _xy = (int(_ac[0]), int(_ac[1]))
                if _xy in waiting_inactive_by_coord and (waiting_inactive_by_coord[_xy] - {int(_dv)}):
                    _added_owner_by_coord[_xy] = int(_dv)
        if _added_owner_by_coord:
            from travian.modules.farm_list import open_farm_lists as _cleanup_open_lists
            _fl_name_by_id = {
                int(fl["id"]): str(fl.get("name") or "").strip()
                for fl in (live_farm_lists or [])
                if fl.get("id") is not None
            }
            _fl_vid_by_id = {
                int(fl["id"]): int(fl["village_id"])
                for fl in (live_farm_lists or [])
                if fl.get("id") is not None and fl.get("village_id") is not None
            }
            _old_wait_deleted = []
            for _sl in live_slots or []:
                if _sl.get("x") is None or _sl.get("y") is None or _sl.get("list_id") is None or _sl.get("slot_id") is None:
                    continue
                _xy = (int(_sl["x"]), int(_sl["y"]))
                _new_owner = _added_owner_by_coord.get(_xy)
                if _new_owner is None or bool(_sl.get("active")) or _slot_has_running_attacks(_sl):
                    continue
                _lid = int(_sl["list_id"])
                _lname = str(_sl.get("list_name") or _fl_name_by_id.get(_lid, "")).strip()
                _svid = int(_sl["village_id"]) if _sl.get("village_id") is not None else _fl_vid_by_id.get(_lid)
                if _svid == _new_owner or _lname.lower() not in _waiting_names_lc:
                    continue
                try:
                    _ok = _delete_slot_from_managed_list_ui(page, _lid, _sl["slot_id"], _lname)
                    if not _ok:
                        _cleanup_open_lists(page, fresh=True)
                        _ok = _delete_slot_from_managed_list_ui(page, _lid, _sl["slot_id"], _lname)
                    if _ok:
                        ui_sync_results[_new_owner]["deleted"] = int(ui_sync_results[_new_owner].get("deleted", 0)) + 1
                        _old_wait_deleted.append(f"{_lname}:{_xy[0]}|{_xy[1]}@{_svid}->{_new_owner}")
                except Exception as _dexc:
                    ui_sync_results[_new_owner].setdefault("errors", []).append(
                        f"cleanup_old_waiting:{_xy[0]}|{_xy[1]}:{_dexc}"
                    )
            if _old_wait_deleted:
                print("dead_farm: removed transferred waiting rows " + " ".join(_old_wait_deleted[:30]), flush=True)

    _bs_checkpoint('dead_farm:The sync above ran on the snapshot taken before the UI chang')
    # The sync above ran on the snapshot taken before the UI changes, so re-read the managed
    # lists afterwards and write the final in-game list/active state back to SQLite.
    if page is not None and not effective_dry_run:
        try:
            try:
                after = load_live_dead_farm_context(page, config, db, server)
            except Exception:
                from travian.modules.farm_list import open_farm_lists as _ps_open
                page.wait_for_timeout(2000)
                _ps_open(page, fresh=True)
                after = load_live_dead_farm_context(page, config, db, server)
            after_lists = after.get("farm_lists") or []
            after_names = {
                int(fl["id"]): str(fl.get("name") or "").strip()
                for fl in after_lists
                if fl.get("id") is not None
            }
            after_vids = {
                int(fl["id"]): int(fl["village_id"])
                for fl in after_lists
                if fl.get("id") is not None and fl.get("village_id") is not None
            }
            from travian.modules.farm_manager import is_finder_role as _df_is_finder_post
            deduped = 0 if _df_is_finder_post() else _dedupe_active_managed_slots(
                page,
                after.get("slots") or [],
                after_lists,
                canonical_owner=canonical_owner,
                pending_list_name=pending_list_name,
                failed_list_name=failed_list_name,
            )
            if deduped:
                print(
                    "dead_farm: post-sync dedupe deactivated "
                    + " ".join(f"{ln}:{x}|{y}@{vid}" for vid, ln, x, y in deduped),
                    flush=True,
                )
                after = load_live_dead_farm_context(page, config, db, server)
                after_lists = after.get("farm_lists") or []
                after_names = {
                    int(fl["id"]): str(fl.get("name") or "").strip()
                    for fl in after_lists
                    if fl.get("id") is not None
                }
                after_vids = {
                    int(fl["id"]): int(fl["village_id"])
                    for fl in after_lists
                    if fl.get("id") is not None and fl.get("village_id") is not None
                }
            # Sword-locked targets: switch off every active managed probe/tier row on ANY village
            # (a target can sit on its old village after a rebalance), so no village keeps raiding it.
            persisted_locked_ids = {
                int(t["village_id"])
                for t in all_targets
                if str(t.get("state") or "") == STATE_SCOUT_FAILED_INACTIVE
                or str(t.get("fail_reason") or "").startswith(
                    ("zero_haul_cranny:", "raid_red_sword", "raid_yellow_sword")
                )
            }
            locked_ids = set(sword_locked) | set(zero_haul_locked) | persisted_locked_ids
            if locked_ids:
                from travian.modules.farm_list import (
                    deactivate_slot as _lock_deactivate,
                    open_farm_lists as _lock_open_lists,
                )

                locked_coords = {
                    (int(t["x"]), int(t["y"])) for t in all_targets if int(t["village_id"]) in locked_ids
                }
                locked_closed = []
                waiting_lists = {pending_list_name.lower(), failed_list_name.lower()}
                from travian.modules.farm_manager import is_finder_role as _df_is_finder_lock
                lock_candidates = [] if _df_is_finder_lock() else [
                    sl
                    for sl in (after.get("slots") or [])
                    if sl.get("x") is not None
                    and sl.get("y") is not None
                    and sl.get("list_id") is not None
                    and sl.get("slot_id") is not None
                    and sl.get("active")
                    and (int(sl["x"]), int(sl["y"])) in locked_coords
                    and is_managed_dead_farm_list(str(sl.get("list_name") or after_names.get(int(sl["list_id"]), "")).strip())
                    and str(sl.get("list_name") or after_names.get(int(sl["list_id"]), "")).strip().lower() not in waiting_lists
                ]
                if lock_candidates:
                    try:
                        # load_live_dead_farm_context leaves the browser on a village troops page;
                        # navigate back to the farm-list page before switching off locked rows.
                        _lock_open_lists(page, fresh=True)
                    except Exception as exc:
                        print(f"dead_farm: lockout open_farm_lists failed: {type(exc).__name__}", flush=True)
                for sl in lock_candidates:
                    xy = (int(sl["x"]), int(sl["y"]))
                    lid = int(sl["list_id"])
                    lname = str(sl.get("list_name") or after_names.get(lid, "")).strip()
                    try:
                        ok = _lock_deactivate(page, lid, sl["slot_id"])
                        if not ok:
                            _lock_open_lists(page, fresh=True)
                            ok = _lock_deactivate(page, lid, sl["slot_id"])
                        if ok:
                            sl["active"] = False
                            locked_closed.append(f"{lname}:{xy[0]}|{xy[1]}")
                        else:
                            from travian.modules.farm_list import LAST_CLOSE_FAIL as _lcf
                            print(f"dead_farm: lockout close failed {lname} {xy[0]}|{xy[1]}: {_lcf}", flush=True)
                    except Exception as exc:
                        print(f"dead_farm: sword lockout close failed {lname} {xy[0]}|{xy[1]}: {type(exc).__name__}", flush=True)
                if locked_closed:
                    print("dead_farm: sword lockout closed " + " ".join(locked_closed), flush=True)
                    after = load_live_dead_farm_context(page, config, db, server)
                    after_lists = after.get("farm_lists") or []
                    after_names = {
                        int(fl["id"]): str(fl.get("name") or "").strip()
                        for fl in after_lists
                        if fl.get("id") is not None
                    }
                    after_vids = {
                        int(fl["id"]): int(fl["village_id"])
                        for fl in after_lists
                        if fl.get("id") is not None and fl.get("village_id") is not None
                    }
            _LIVE_SYNC_SEEN.clear()
            _seen_managed_tvids: set[int] = set()
            for sl in after.get("slots") or []:
                if sl.get("x") is None or sl.get("y") is None or sl.get("list_id") is None:
                    continue
                lid = int(sl["list_id"])
                lname = str(sl.get("list_name") or after_names.get(lid, "")).strip()
                if not is_managed_dead_farm_list(lname):
                    continue
                svid = sl.get("village_id") if sl.get("village_id") is not None else after_vids.get(lid)
                tvid = _vid_by_xy.get((int(sl["x"]), int(sl["y"])))
                if svid is None or tvid is None:
                    continue
                _seen_managed_tvids.add(int(tvid))
                _sync_live_slot_state(db, server, tvid, lname, bool(sl.get("active")), pending_list_name, failed_list_name)
            if after_lists and after.get("slots") and _seen_managed_tvids:
                _cleared_stale = 0
                for _t in db.list_targets(server):
                    _fln = str(_t.get("farm_list_name") or "").strip()
                    if not _fln or not is_managed_dead_farm_list(_fln):
                        continue
                    _tvid = int(_t["village_id"])
                    if _tvid not in _seen_managed_tvids:
                        db.update_target(server, _tvid, farm_list_name="", slot_active=0)
                        _cleared_stale += 1
                if _cleared_stale:
                    print(f"dead_farm: cleared {_cleared_stale} stale DB managed farm_list_name entries absent in game", flush=True)
        except Exception as exc:
            print(f"dead_farm: post-sync live reread failed: {type(exc).__name__}", flush=True)


    _bs_checkpoint('dead_farm:Inactive auto-dead tierprobe rows whose latest report is gre')
    # Inactive auto-dead tier/probe rows whose latest report is green with loot, and whose
    # sync plan does not keep them off, must be switched on. The troop-update path can leave
    # them off (live auto-dead-1-10@02 XAGUSD -139|-61 stayed off after a completed sync).
    from travian.modules.farm_manager import is_finder_role as _df_is_finder_reopen
    if page is not None and not effective_dry_run and not _df_is_finder_reopen():
        try:
            from travian.modules.farm_list import activate_slot as _reopen_activate, open_farm_lists as _reopen_open
            _keep_off = set()
            for _sp in (sync_plans or {}).values():
                for _a in getattr(_sp, "actions", []) or []:
                    if not bool(getattr(_a, "active", False)):
                        _keep_off.add((int(_a.x), int(_a.y)))
            _ctx = after if "after" in locals() and isinstance(after, dict) else load_live_dead_farm_context(page, config, db, server)
            _lists = _ctx.get("farm_lists") or []
            _names = {int(fl["id"]): str(fl.get("name") or "").strip() for fl in _lists if fl.get("id") is not None}
            _waiting = {str(pending_list_name).lower(), str(failed_list_name).lower(), "auto-dead-waiting", "auto-dead-failed", "auto-dead-pending"}
            _locked_xy = set(player_locked_coords or set())
            _active_anywhere = {
                (int(s["x"]), int(s["y"]))
                for s in (_ctx.get("slots") or [])
                if s.get("active") and s.get("x") is not None and s.get("y") is not None
            }
            _deduped_xy = {
                (int(_dx), int(_dy))
                for _, _, _dx, _dy in (locals().get("deduped") or [])
            }
            _opened = False
            _reopened = []
            _reopen_fail = []
            for sl in _ctx.get("slots") or []:
                if sl.get("active") or sl.get("x") is None or sl.get("y") is None or sl.get("list_id") is None or sl.get("slot_id") is None:
                    continue
                lid = int(sl["list_id"])
                lname = str(sl.get("list_name") or _names.get(lid, "")).strip()
                low = lname.lower()
                if not low.startswith("auto-dead-") or low in _waiting:
                    continue
                if _slot_has_running_attacks(sl):
                    continue
                if not _latest_green_with_haul(sl):
                    continue
                xy = (int(sl["x"]), int(sl["y"]))
                if xy in _keep_off or xy in _locked_xy or xy in _active_anywhere or xy in _deduped_xy:
                    continue
                if not _opened:
                    _reopen_open(page, fresh=True)
                    _opened = True
                ok = _reopen_activate(page, lid, sl["slot_id"])
                if not ok:
                    _reopen_open(page, fresh=True)
                    ok = _reopen_activate(page, lid, sl["slot_id"])
                label = f"{lname} {xy[0]}|{xy[1]}"
                if ok:
                    sl["active"] = True
                    _active_anywhere.add(xy)
                    _reopened.append(label)
                else:
                    _reopen_fail.append(label)
            if _reopened or _reopen_fail:
                print(
                    "dead_farm: green-haul inactive reopen "
                    + f"opened={_reopened} failed={_reopen_fail}",
                    flush=True,
                )
        except Exception as _re_exc:
            print(f"dead_farm: green-haul inactive reopen skipped {type(_re_exc).__name__}: {_re_exc}", flush=True)

    # 4d. Tightly-capped clutter cleanup LAST: drain legacy inactive rows from active auto-dead-*
    # lists and legacy auto-dead-failed/pending without ever blocking player_pause, manual_opt, or oasis sends.
    clutter_cleanup_summary: dict[str, Any] = {"deleted": 0, "by_list": {}, "errors": []}
    _bs_checkpoint('dead_farm:If')
    from travian.modules.farm_manager import is_finder_role as _df_is_finder_clutter
    if page is not None and not effective_dry_run and not _df_is_finder_clutter():
        try:
            _cl_ctx = after if "after" in locals() and isinstance(after, dict) else load_live_dead_farm_context(page, config, db, server)
            clutter_cleanup_summary = cleanup_managed_inactive_clutter(
                page,
                _cl_ctx.get("slots") or [],
                _cl_ctx.get("farm_lists") or [],
                waiting_list_name=pending_list_name,
                max_deletes=CLUTTER_CLEANUP_MAX_DELETES,
                max_seconds=CLUTTER_CLEANUP_MAX_SECONDS,
            )
            if clutter_cleanup_summary.get("deleted") or clutter_cleanup_summary.get("errors"):
                print(
                    f"dead_farm: clutter_cleanup deleted={clutter_cleanup_summary.get('deleted', 0)} "
                    f"by_list={clutter_cleanup_summary.get('by_list', {})} "
                    f"errors={len(clutter_cleanup_summary.get('errors', []))} "
                    f"diag={clutter_cleanup_summary.get('diag', [])[:3]}",
                    flush=True,
                )
        except Exception as _cexc:
            print(f"dead_farm: clutter_cleanup skipped {type(_cexc).__name__}: {_cexc}", flush=True)

    _bs_checkpoint('dead_farm:4d2. Standby invariant every row on auto-dead-waiting  pendi')
    # 4d2. Standby invariant: every row on auto-dead-waiting / pending / failed must be inactive.
    from travian.modules.farm_manager import is_finder_role as _df_is_finder_standby
    if page is not None and not effective_dry_run and not _df_is_finder_standby():
        try:
            _sb_ctx = load_live_dead_farm_context(page, config, db, server)
            standby_summary = enforce_standby_lists_inactive(
                page, _sb_ctx.get("slots") or [], _sb_ctx.get("farm_lists") or []
            )
            if standby_summary.get("checked") or standby_summary.get("errors"):
                print(
                    f"dead_farm: standby_inactive active_found={standby_summary.get('checked', 0)} "
                    f"deactivated={standby_summary.get('deactivated', 0)} "
                    f"rows={standby_summary.get('rows', [])[:20]} errors={standby_summary.get('errors', [])[:5]}",
                    flush=True,
                )
        except Exception as _sbexc:
            print(f"dead_farm: standby_inactive skipped {type(_sbexc).__name__}: {_sbexc}", flush=True)

    _bs_checkpoint('dead_farm:4e. Ensure ALL farm lists oasis manual auto-dead- have onlyL')
    # 4e. Ensure ALL farm lists (oasis, manual, auto-dead-*) have onlyLosses ("只建立有損失的報告") enabled
    if page is not None and not effective_dry_run:
        try:
            _ol_lists = (_cl_ctx.get("farm_lists") if "_cl_ctx" in locals() and isinstance(_cl_ctx, dict) else live_farm_lists) or []
            _ol_res = ensure_managed_lists_only_losses(page, _ol_lists)
            if _ol_res.get("updated") or _ol_res.get("errors"):
                print(
                    f"dead_farm: only_losses updated={_ol_res.get('updated', 0)} errors={len(_ol_res.get('errors', []))}",
                    flush=True,
                )
        except Exception as _olexc:
            print(f"dead_farm: only_losses skipped {type(_olexc).__name__}: {_olexc}", flush=True)

    # 5. Catapult demolition of Residence / Palace / Command Center
    catapult_dispatches: list[dict[str, Any]] = []
    _bs_checkpoint('dead_farm:Try')
    try:
        cata_enabled = bool(get_param(config, "dead_farm.catapult_enabled"))
        if cata_enabled:
            from dataclasses import replace as _cata_replace
            from travian.modules.dead_farm_catapult import (
                fetch_and_ingest_catapult_reports,
                plan_catapult_demolitions,
                send_catapult_attack,
            )
            from travian.modules.farm_rules import (
                dead_farm_surplus_budget as _cata_surplus_budget,
                speed_inputs as _cata_speed_inputs,
            )
            from travian.modules.farm_send import _list_kind_for_priority as _cata_list_kind

            if page is not None and not effective_dry_run:
                if _pre_cata_ingested:
                    cata_reports = _pre_cata_reports
                else:
                    cata_reports = fetch_and_ingest_catapult_reports(
                        page, db, server, own_player_ids=own_player_ids, now=ts
                    )
                if cata_reports:
                    print(
                        f"dead_farm: catapult reports ingested={len(cata_reports)} "
                        f"lockouts={sum(1 for r in cata_reports if r.get('troop_lockout'))}",
                        flush=True,
                    )
                    if any(r.get("troop_lockout") for r in cata_reports):
                        try:
                            from travian.modules.dead_farm_player_pause import run_player_troop_pause as _cata_pp

                            def _cata_pp_reload():
                                _lv = load_live_dead_farm_context(page, config, db, server)
                                return _lv.get("farm_lists") or [], _lv.get("slots") or []

                            _cpp_res = _cata_pp(
                                page,
                                db,
                                server,
                                farm_lists=live_farm_lists,
                                slots=live_slots,
                                own_player_ids=own_player_ids,
                                dry_run=False,
                                now=ts,
                                reload_live=_cata_pp_reload,
                            )
                            print(
                                f"dead_farm: catapult player_pause paused={_cpp_res.get('paused', 0)} "
                                f"alerts_sent={_cpp_res.get('alerts_sent', 0)}",
                                flush=True,
                            )
                        except Exception as _cppe:
                            print(f"dead_farm: catapult player_pause error {type(_cppe).__name__}: {_cppe}", flush=True)
            db.expire_past_eta_catapult_missions(server, now=ts)
            cata_dry_run = bool(effective_dry_run or get_param(config, "dead_farm.catapult_dry_run"))
            cata_cooldown = float(get_param(config, "dead_farm.catapult_cooldown_hours"))
            cata_max_intel_age = float(get_param(config, "dead_farm.catapult_max_intel_age_hours"))
            cata_max_dist = float(get_param(config, "dead_farm.catapult_max_distance"))
            cata_max_cycle = int(get_param(config, "dead_farm.catapult_max_per_cycle"))
            cata_villages = get_param(config, "dead_farm.catapult_villages")
            cata_excl = get_param(config, "dead_farm.catapult_excluded_alliances")
            cata_allow = get_param(config, "dead_farm.catapult_allowed_alliances")
            alliance_policies = ((config.get("params") or {}).get("dead_farm") or {}).get("alliance_policies")
            busy_cata = db.active_or_recent_catapult_target_ids(server, cooldown_hours=cata_cooldown, now=ts)
            busy_cata_wall = db.active_or_recent_catapult_target_ids(
                server, cooldown_hours=cata_cooldown, now=ts, building_types=("wall",)
            )
            # Prune expired deterministic-failure cooldowns so one broken target never hogs every slot.
            for _sk_key, _sk_until in list(_CATA_SKIP_UNTIL.items()):
                if _sk_until <= ts:
                    _CATA_SKIP_UNTIL.pop(_sk_key, None)
                elif _sk_key[0] == server:
                    busy_cata.add(int(_sk_key[1]))

            # Build oasis-safe village supplies for catapult planning so escorts never starve oasis troops
            _fl_rules_cata = ((config.get("automations") or {}).get("farm_list") or {}).get("rules") or {}
            _fl_by_id_cata = {
                int(fl["id"]): fl for fl in (live_farm_lists or []) if fl.get("id") is not None
            }
            _rows_by_lid_cata: dict[int, list[dict]] = {}
            for _sl in (live_slots or []):
                if _sl.get("list_id") is not None:
                    _rows_by_lid_cata.setdefault(int(_sl["list_id"]), []).append(_sl)
            from travian.modules.troop_ledger import inflight as _cata_inflight
            from travian.modules.farm_rules import clear_demand as _cata_clear_demand, CLEAR_DEMAND_BUFFER as _CATA_BUF

            _cata_snap = (live or {}).get("troop_snapshot") if isinstance(live, dict) else None
            _cata_non_oasis_comm = {
                int(_vid): dict(_bags.get("non") or {})
                for _vid, _bags in _cata_inflight().items()
            }
            cata_village_supplies: list[VillageSupply] = []
            escort_reserves: dict[tuple[int, str], int] = {}
            escort_affordable_by_vid: dict[int, dict[str, int]] = {}
            for _v in villages_list:
                _vid_int = int(_v.village_id)
                _home = dict(_v.available_troops or {})
                _snap_tot = (
                    _cata_snap.total_for(_vid_int)
                    if _cata_snap is not None and hasattr(_cata_snap, "total_for")
                    else {}
                )
                if not _snap_tot:
                    _snap_tot = {str(u): int(c) for u, c in (getattr(_v, "roster_troops", None) or {}).items() if int(c or 0) > 0}
                _oasis_rows = [
                    _sl
                    for _lid, _fl in _fl_by_id_cata.items()
                    if _fl.get("village_id") is not None
                    and int(_fl["village_id"]) == _vid_int
                    and _cata_list_kind(_fl, _rows_by_lid_cata.get(_lid, [])) == "oasis"
                    for _sl in _rows_by_lid_cata.get(_lid, [])
                ]
                _committed: dict[str, int] = dict(_cata_non_oasis_comm.get(_vid_int) or {})
                if _oasis_rows:
                    _v_art, _v_ts = _cata_speed_inputs(_fl_rules_cata, str(_vid_int), ts)
                    _v_pend = int((_fl_rules_cata.get("open_pending") or {}).get(str(_vid_int)) or 0)
                    _steady_rows = _oasis_rows if _v_pend > 0 else [r for r in _oasis_rows if r.get("active")]
                    if _steady_rows:
                        _dem = _cata_clear_demand(
                            _v.tribe,
                            _steady_rows,
                            [],
                            None,
                            world_speed=float(get_param(config, "dead_farm.world_speed") or 1.0),
                            artifact=_v_art,
                            ts_level=_v_ts,
                        )
                        for _u, _sc in (_dem.get("steady") or {}).items():
                            _committed[str(_u)] = _committed.get(str(_u), 0) + int(math.ceil(int(_sc or 0) * _CATA_BUF))
                        for _u, _bc in (_dem.get("burst") or {}).items():
                            if _u not in ("t7", "t8"):
                                escort_reserves[(_vid_int, str(_u))] = int(math.ceil(int(_bc or 0) * _CATA_BUF))
                if _snap_tot:
                    _affordable = {
                        str(_u): max(0, int(_tc or 0) - int(_committed.get(str(_u), 0) or 0))
                        for _u, _tc in _snap_tot.items()
                        if str(_u) not in ("t7", "t8")
                    }
                    escort_affordable_by_vid[_vid_int] = _affordable
                    _safe_troops = dict(_affordable)
                    for _su in ("t7", "t8"):
                        if _su in _home or _su in _snap_tot:
                            _safe_troops[_su] = int(_home.get(_su, _snap_tot.get(_su, 0)) or 0)
                    cata_village_supplies.append(_cata_replace(_v, available_troops=_safe_troops))
                elif _oasis_rows:
                    _v_art, _v_ts = _cata_speed_inputs(_fl_rules_cata, str(_vid_int), ts)
                    _v_pend = int((_fl_rules_cata.get("open_pending") or {}).get(str(_vid_int)) or 0)
                    _v_tot = (_fl_rules_cata.get("plan_total") or {}).get(str(_vid_int))
                    _budget = _cata_surplus_budget(
                        _home,
                        _oasis_rows,
                        tribe=_v.tribe,
                        total_owned=_v_tot,
                        world_speed=float(get_param(config, "dead_farm.world_speed") or 1.0),
                        artifact=_v_art,
                        ts_level=_v_ts,
                        open_pending=_v_pend,
                    )
                    for _u, _hcnt in _home.items():
                        if _u != "t8":
                            escort_reserves[(_vid_int, _u)] = max(
                                0, int(_hcnt or 0) - int(_budget.get(_u, 0) or 0)
                            )
                    _safe_troops = dict(_budget)
                    if "t8" in _home:
                        _safe_troops["t8"] = int(_home["t8"])
                    if "t7" in _home:
                        _safe_troops["t7"] = int(_home["t7"])
                    cata_village_supplies.append(_cata_replace(_v, available_troops=_safe_troops))
                else:
                    cata_village_supplies.append(_v)

            _cata_def_scout_at = db.latest_defense_scout_times(server)
            _cata_pop_drops = db.population_drops_since(server, _cata_def_scout_at)
            _cata_ever_hauled = db.villages_with_positive_wci_haul(server)
            _cata_targets = db.list_targets(server)
            _capital_ids: set[int] = set()
            try:
                with db._connect() as _cap_conn:
                    _cap_day = _cap_conn.execute(
                        "SELECT MAX(snapshot_date) FROM village_snapshots WHERE server = ?",
                        (server,),
                    ).fetchone()[0]
                    if _cap_day:
                        for _cap_row in _cap_conn.execute(
                            "SELECT village_id FROM village_snapshots WHERE server = ? AND snapshot_date = ? AND is_capital = 1",
                            (server, _cap_day),
                        ):
                            _capital_ids.add(int(_cap_row[0]))
            except Exception as _cap_exc:
                print(f"dead_farm: capital lookup skipped {type(_cap_exc).__name__}: {_cap_exc}", flush=True)
            # Observation targets whose residence/palace/CC are gone may have their wall demolished
            # (Peter 2026-12-23: 判斷是不是要拆行宮/城牆). Only rows marked observation_wall_target.
            # Attach defense-scout freshness, post-scout pop drops, and prior WCI haul so stale or
            # cranny-blocked targets never launch catapults.
            _cata_targets = [
                dict(
                    _t,
                    _is_capital=int(_t["village_id"]) in _capital_ids,
                    _allow_wall=(
                        str(_t.get("fail_reason") or "") == "observation_wall_target"
                        or (
                            int(_t.get("wall_level") or 0) > 0
                            and int(_t.get("residence_level") or 0) <= 0
                            and (
                                int(_t["village_id"]) in _capital_ids
                                or int(_t.get("palace_level") or 0) <= 0
                            )
                            and int(_t.get("command_center_level") or 0) <= 0
                        )
                    ),
                    _defense_scout_at=_cata_def_scout_at.get(int(_t["village_id"])),
                    _pop_drop=_cata_pop_drops.get(int(_t["village_id"])),
                    _ever_hauled=(int(_t["village_id"]) in _cata_ever_hauled),
                )
                for _t in _cata_targets
            ]
            _capital_palace = [
                f"{_t['x']}|{_t['y']}"
                for _t in _cata_targets
                if _t.get("_is_capital") and int(_t.get("palace_level") or 0) > 0
            ]
            if _capital_palace:
                print(
                    "dead_farm: capital palace cannot be demolished " + ",".join(_capital_palace[:20]),
                    flush=True,
                )
            _cata_locked_pids: set[int] = set()
            _cata_locked_xy: set[tuple[int, int]] = set()
            try:
                from travian.modules.dead_farm_player_pause import (
                    active_player_locks as _cata_locks,
                    load_owner_index as _cata_owners,
                    locked_player_coords as _cata_locked_coords,
                )

                _cata_locked_pids = {int(p) for p in _cata_locks(db, server)} - {int(p) for p in own_player_ids}
                if _cata_locked_pids:
                    _cata_locked_xy = _cata_locked_coords(db, server, _cata_owners(db, server))
            except Exception as _cl_exc:
                print(f"dead_farm: catapult locked-player lookup skipped {type(_cl_exc).__name__}: {_cl_exc}", flush=True)
            cata_plans = plan_catapult_demolitions(
                _cata_targets,
                cata_village_supplies,
                busy_target_ids=busy_cata,
                busy_wall_target_ids=busy_cata_wall,
                locked_player_ids=_cata_locked_pids,
                locked_coords=_cata_locked_xy,
                own_player_ids=own_player_ids,
                alliance_policies=alliance_policies,
                excluded_alliances=cata_excl,
                allowed_alliances=cata_allow,
                catapult_villages=cata_villages,
                max_distance=cata_max_dist,
                max_per_cycle=cata_max_cycle,
                map_radius=map_radius,
                now=ts,
                max_intel_age_hours=cata_max_intel_age,
                require_fresh_intel=True,
                require_cranny_intel=True,
            )
            # Re-queue non-busy eligible targets whose defense intel is missing, stale, or saw a pop drop
            # (or whose cranny/resource intel is still missing) before the next catapult cycle.
            from travian.modules.dead_farm_catapult import (
                ELIGIBLE_CATAPULT_STATES as _CATA_STATES,
                cranny_intel_block_reason as _cata_cranny_block,
                defense_intel_block_reason as _cata_intel_block,
                is_alliance_catapult_allowed as _cata_allow_fn,
                select_target_building as _cata_sel_bldg,
            )
            from travian.modules.dead_farm_map import toroidal_distance as _cata_tdist
            from travian.modules.dead_farm_scout import (
                STATE_SCOUT_DEF_QUEUED as _CATA_DEF_Q,
                STATE_SCOUT_RES_QUEUED as _CATA_RES_Q,
            )
            _elig_v_all = [
                v for v in cata_village_supplies
                if int((v.available_troops or {}).get("t8", 0) or 0) >= 4
                or int((v.available_troops or {}).get("t7", 0) or 0) >= 10
            ]
            from travian.modules.dead_farm_scout import scout_outstanding as _scout_outstanding
            _stale_requeued: list[str] = []
            for _ct in _cata_targets:
                _vid_q = int(_ct["village_id"])
                if _vid_q in busy_cata and _vid_q in busy_cata_wall:
                    continue
                if _cata_locked_pids or _cata_locked_xy:
                    try:
                        _pid_q = int(_ct.get("player_id") or 0)
                    except (TypeError, ValueError):
                        _pid_q = 0
                    if (_pid_q and _pid_q in _cata_locked_pids) or (int(_ct["x"]), int(_ct["y"])) in _cata_locked_xy:
                        continue
                if _ct.get("has_defenders") != 0 or str(_ct.get("state") or "") not in _CATA_STATES:
                    continue
                _fr_q = str(_ct.get("fail_reason") or "").strip()
                if _fr_q and not (_fr_q == "observation_wall_target" and _ct.get("_allow_wall")):
                    continue
                if not _cata_allow_fn(_ct, alliance_policies=alliance_policies, excluded_alliances=cata_excl, allowed_alliances=cata_allow, own_player_ids=own_player_ids):
                    continue
                _binfo_q = _cata_sel_bldg(_ct)
                if _binfo_q is None:
                    continue
                if _vid_q in (busy_cata_wall if _binfo_q[0] == "wall" else busy_cata):
                    continue
                if _elig_v_all and min(_cata_tdist(v.x, v.y, int(_ct["x"]), int(_ct["y"]), map_radius=map_radius) for v in _elig_v_all) > float(cata_max_dist):
                    continue
                _cblk_q = _cata_cranny_block(_ct, require_cranny_intel=True)
                if _cblk_q == "cranny_gt_warehouse":
                    continue
                from travian.modules.observation_scout import _resources as _cq_res, lootable_above_cranny as _cq_loot
                _cq_l = _cq_loot(_cq_res(_ct))
                # lootable == 0 only means the current stock is inside the cranny.
                # If a wall or residence is still standing, still refresh defense intel
                # so demolition can proceed. cranny > warehouse is already excluded above.
                if _cq_l is not None and _cq_l <= 0 and _cata_sel_bldg(_ct) is None:
                    continue
                _blk_q = _cata_intel_block(_ct, now=ts, max_intel_age_hours=cata_max_intel_age, require_fresh_intel=True)
                if (_blk_q or _cblk_q == "missing_cranny_intel") and _scout_outstanding(_ct, ts):
                    # The requested intel is already on its way; wait for that report.
                    continue
                if _blk_q:
                    if not cata_dry_run:
                        db.update_target(
                            server,
                            _vid_q,
                            state=_CATA_DEF_Q,
                            fail_reason="",
                            next_scout_after=None,
                            updated_at=ts,
                        )
                    _stale_requeued.append(f"{_ct['x']}|{_ct['y']}:{_blk_q}")
                elif _cblk_q == "missing_cranny_intel":
                    if not cata_dry_run:
                        db.update_target(
                            server,
                            _vid_q,
                            state=_CATA_RES_Q,
                            next_scout_after=None,
                            updated_at=ts,
                        )
                    _stale_requeued.append(f"{_ct['x']}|{_ct['y']}:{_cblk_q}")
            # scouted_ready rows with a standing residence/wall and a future next_scout_after
            # (live 22|57 next scout 2027-01-05) never entered the defense queue, so demolition
            # stayed blocked on stale intel. Queue them now.
            for _ct in _cata_targets:
                if str(_ct.get("state") or "") not in ("scouted_ready", "active"):
                    continue
                if _ct.get("has_defenders") not in (0, False):
                    continue
                if _cata_sel_bldg(_ct) is None:
                    continue
                if not _cata_allow_fn(_ct, alliance_policies=alliance_policies, excluded_alliances=cata_excl, allowed_alliances=cata_allow, own_player_ids=own_player_ids):
                    continue
                if int(_ct["village_id"]) in busy_cata or int(_ct["village_id"]) in busy_cata_wall:
                    continue
                _blk_force = _cata_intel_block(_ct, now=ts, max_intel_age_hours=cata_max_intel_age, require_fresh_intel=True)
                if not _blk_force:
                    continue
                if _scout_outstanding(_ct, ts):
                    continue
                _xyf = f"{_ct['x']}|{_ct['y']}"
                if any(item.startswith(_xyf + ":") for item in _stale_requeued):
                    continue
                if not cata_dry_run:
                    db.update_target(
                        server,
                        int(_ct["village_id"]),
                        state=_CATA_DEF_Q,
                        fail_reason="",
                        next_scout_after=None,
                        updated_at=ts,
                    )
                _stale_requeued.append(f"{_xyf}:{_blk_force}:force_standing")
            if _stale_requeued:
                print(f"dead_farm: catapult intel stale -> queued defense rescout={_stale_requeued}", flush=True)
            if not cata_plans:
                _elig_v = _elig_v_all
                _sk = {"busy": 0, "alliance": 0, "dist": 0, "stale": 0, "eligible": 0}
                for _ct in _cata_targets:
                    _fr_d = str(_ct.get("fail_reason") or "").strip()
                    if _ct.get("has_defenders") != 0 or str(_ct.get("state") or "") not in _CATA_STATES or (_fr_d and not (_fr_d == "observation_wall_target" and _ct.get("_allow_wall"))):
                        continue
                    if _cata_sel_bldg(_ct) is None:
                        continue
                    if int(_ct["village_id"]) in busy_cata:
                        _sk["busy"] += 1
                    elif not _cata_allow_fn(_ct, alliance_policies=alliance_policies, excluded_alliances=cata_excl, allowed_alliances=cata_allow, own_player_ids=own_player_ids):
                        _sk["alliance"] += 1
                    elif not _elig_v or min(_cata_tdist(v.x, v.y, int(_ct["x"]), int(_ct["y"]), map_radius=map_radius) for v in _elig_v) > float(cata_max_dist):
                        _sk["dist"] += 1
                    elif _cata_intel_block(_ct, now=ts, max_intel_age_hours=cata_max_intel_age, require_fresh_intel=True):
                        _sk["stale"] += 1
                    else:
                        _sk["eligible"] += 1
                print(
                    f"dead_farm: catapult no_dispatch t8_villages={len(_elig_v)} "
                    f"busy={_sk['busy']} alliance_blocked={_sk['alliance']} "
                    f"beyond_max_dist={_sk['dist']} stale_intel={_sk['stale']} remaining_eligible={_sk['eligible']}",
                    flush=True,
                )
            for cplan in cata_plans:
                _bs_checkpoint('dead_farm:for cplan in cata_plans:')
                cres = send_catapult_attack(
                    page,
                    cplan,
                    store=db,
                    server=server,
                    dry_run=cata_dry_run,
                    now=ts,
                    min_escort_reserve=escort_reserves.get((cplan.source_village_id, cplan.escort_unit), 0),
                    affordable_escort=escort_affordable_by_vid.get(int(cplan.source_village_id)),
                    alliance_policies=alliance_policies,
                    excluded_alliances=cata_excl,
                    allowed_alliances=cata_allow,
                    own_player_ids=own_player_ids,
                    max_intel_age_hours=cata_max_intel_age,
                )
                catapult_dispatches.append(cres)
                if cres.get("sent"):
                    _su = "t7" if cplan.building_type == "wall" else "t8"
                    print(
                        f"dead_farm: catapult SENT normal_attack {cplan.source_village_name}({cplan.source_village_id}) "
                        f"-> {cplan.target_x}|{cplan.target_y} {cplan.building_type} lv{cplan.building_level} "
                        f"{_su}={cplan.catapults} {cplan.escort_unit}={cplan.escort_count} dur={cres.get('duration')}",
                        flush=True,
                    )
                elif cres.get("error"):
                    _err = str(cres.get("error"))
                    if cres.get("in_transit"):
                        _retry_s = int(cres.get("retry_after_s") or 180)
                        _CATA_RETRY_AT[(server, int(cplan.target_village_id))] = ts + _retry_s
                        print(
                            f"dead_farm: catapult deferred_in_transit {cplan.target_x}|{cplan.target_y} "
                            f"{cplan.building_type} lv{cplan.building_level}: {_err} retry_after={_retry_s}s",
                            flush=True,
                        )
                    else:
                        if _err.startswith(("catapult_target_option_missing:", "alliance_catapult_forbidden:")):
                            _CATA_SKIP_UNTIL[(server, int(cplan.target_village_id))] = ts + 3600.0
                        print(
                            f"dead_farm: catapult skipped {cplan.target_x}|{cplan.target_y} "
                            f"{cplan.building_type} lv{cplan.building_level}: {_err}",
                            flush=True,
                        )
    except Exception as _cexc:
        print(f"dead_farm: catapult phase error {type(_cexc).__name__}: {_cexc}", flush=True)

    scouts_sent = sum(1 for s in scout_dispatches if s.get("sent"))
    ui_added = sum(int(v.get("added", 0)) for v in ui_sync_results.values())
    ui_updated = sum(int(v.get("updated", 0)) for v in ui_sync_results.values())
    ui_deactivated = sum(int(v.get("deactivated", 0)) for v in ui_sync_results.values())
    ui_deleted = sum(int(v.get("deleted", 0)) for v in ui_sync_results.values())
    ui_deferred_budget = sum(int(v.get("deferred_budget", 0)) for v in ui_sync_results.values())
    ui_created = sum(len(v.get("created_lists", [])) for v in ui_sync_results.values())
    ui_errors = [err for v in ui_sync_results.values() for err in (v.get("errors") or [])]
    print(
        f"dead_farm: dry_run={effective_dry_run} map_synced={map_synced} "
        f"reports_ingested={len(ingested_reports)} "
        f"discovered={discovered} excluded_dedupe={excluded_by_dedupe} "
        f"existing_coords={len(all_existing_coords)} "
        f"scouts_sent={scouts_sent}/{len(scout_dispatches)} "
        f"raiders={len(per_village_plans)} ui_created={ui_created} ui_added={ui_added} "
        f"ui_updated={ui_updated} ui_deactivated={ui_deactivated} ui_deleted={ui_deleted} "
        f"ui_deferred={ui_deferred_budget} ui_errors={len(ui_errors)} "
        f"ui_timing=({__import__('travian.modules.farm_list_ui', fromlist=['format_ui_timing']).format_ui_timing()})",
        flush=True,
    )
    _bs_checkpoint('dead_farm:If')
    if ui_errors:
        print(f"dead_farm: ui_errors sample={ui_errors[:3]}", flush=True)

    return {
        "skipped": False,
        "dry_run": effective_dry_run,
        "map_synced": map_synced,
        "ingested_reports": ingested_reports,
        "discovered_candidates": discovered,
        "excluded_by_dedupe": excluded_by_dedupe,
        "existing_coords_count": len(all_existing_coords),
        "scout_dispatches": scout_dispatches,
        "per_village_plans": per_village_plans,
        "sync_plans": sync_plans,
        "ui_sync_results": ui_sync_results,
        "catapult_dispatches": catapult_dispatches,
        "manual_opt_summary": manual_opt_summary,
        "player_pause_summary": player_pause_summary,
    }
