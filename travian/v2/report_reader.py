"""Read-only per-cycle report reader for the v2 discovery pipeline.

v2 reads the scout reports and the demolition reports of its own tracked targets on
every orchestrator cycle and stores them in dead_farms.sqlite3 (scout_reports and
catapult_missions). It never changes v1 target states and never writes to the game.
This replaces waiting for the periodic report_collector (every 120-180 minutes).
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin

SCOUT_LIST_JS = """() => {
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
        out.push({ report_id: rid, href: href });
    }
    return out;
}"""

OVERVIEW_JS = """() => {
    const out = [];
    for (const tr of document.querySelectorAll("table#overview tbody tr")) {
        const cb = tr.querySelector("input[type=checkbox]");
        const a = tr.querySelector("a[href*='reportId='], a[href^='?id='], a[href*='report?id='], a[href*='berichte.php?id=']");
        if (!a) continue;
        const href = a.getAttribute("href") || "";
        let title = (a.textContent || "").trim();
        if (!title) {
            for (const la of tr.querySelectorAll("a")) {
                const t = (la.textContent || "").trim();
                if (t) { title = t; break; }
            }
        }
        const mRep = href.match(/[?&]reportId=([^&%|]+)/);
        let rid = mRep ? mRep[1] : (cb ? String(cb.value || "").trim() : "");
        if (!rid) {
            const m = href.match(/[?&]id=([^&%|]+)/);
            rid = m ? m[1] : "";
        }
        out.push({ report_id: rid, href: href, text: title });
    }
    return out;
}"""

REPORT_HTML_JS = """() => {
    const root = document.querySelector("#reportWrapper, .reportWrapper, .report, .paper, #content .contentContainer, #content") || document.body;
    return root ? root.innerHTML : "";
}"""


def _goto(page: Any, url: str) -> None:
    from travian.modules.patrol import _goto as goto

    goto(page, url)
    if hasattr(page, "wait_for_timeout"):
        page.wait_for_timeout(500)


def read_scout_reports(
    page: Any,
    store: Any,
    server: str,
    *,
    tracked_vids: set[int],
    coords_to_vid: dict[tuple[int, int], int],
    now: float,
    limit: int = 20,
    max_pages: int = 3,
) -> dict[str, Any]:
    """Read new scout reports and store those for tracked targets. Read-only on the game."""
    from travian.modules.dead_farm_scout import parse_scout_report_html

    result = {"opened": 0, "stored": 0, "errors": []}
    if page is None or not tracked_vids:
        return result
    base = server.rstrip("/")
    listing = f"{base}/report/scouting"
    rows: list[dict[str, Any]] = []
    for n in range(1, max_pages + 1):
        try:
            _goto(page, listing if n == 1 else f"{listing}?page={n}")
            page_rows = page.evaluate(SCOUT_LIST_JS) or []
        except Exception as exc:  # navigation failure: try again next cycle
            result["errors"].append(f"scout_list: {type(exc).__name__}: {exc}")
            break
        fresh = 0
        for r in page_rows:
            rid = str(r.get("report_id") or "").strip()
            if not rid:
                continue
            rows.append(r)
            if not store.is_scout_report_processed(server, rid):
                fresh += 1
        if not page_rows or fresh == 0 or len(page_rows) < 10:
            break

    seen: set[str] = set()
    for r in rows:
        if result["opened"] >= limit:
            break
        rid = str(r.get("report_id") or "").strip()
        if not rid or rid in seen or store.is_scout_report_processed(server, rid):
            continue
        seen.add(rid)
        result["opened"] += 1
        try:
            _goto(page, urljoin(listing, str(r.get("href") or "")))
            html = page.evaluate(REPORT_HTML_JS) or ""
            parsed = parse_scout_report_html(html, report_id=rid)
        except Exception as exc:
            result["errors"].append(f"scout_report {rid}: {type(exc).__name__}: {exc}")
            continue
        if parsed.scout_type == "non_scout":
            store.mark_scout_report_processed(server, rid, target_village_id=None, now=now)
            continue
        if parsed.target_x is None or parsed.target_y is None:
            continue
        vid = coords_to_vid.get((int(parsed.target_x), int(parsed.target_y)))
        if vid is not None and int(vid) in tracked_vids:
            store.record_scout_report(
                server,
                int(vid),
                scout_type=parsed.scout_type,
                scout_sent=int(parsed.scout_sent or 0),
                scout_lost=int(parsed.scout_lost or 0),
                has_defenders=bool(parsed.has_defenders),
                defenders=parsed.defenders,
                wall_level=parsed.wall_level,
                residence_level=parsed.residence_level,
                palace_level=parsed.palace_level,
                command_center_level=parsed.command_center_level,
                wood=parsed.wood,
                clay=parsed.clay,
                iron=parsed.iron,
                crop=parsed.crop,
                total_resources=parsed.total_resources,
                report_id=rid,
                created_at=now,
            )
            result["stored"] += 1
        store.mark_scout_report_processed(server, rid, target_village_id=vid, now=now)
    return result


def read_demolition_reports(
    page: Any,
    store: Any,
    server: str,
    missions: list[dict[str, Any]],
    *,
    now: float,
    per_target_limit: int = 4,
) -> dict[str, Any]:
    """For landed v2 demolition missions, read the target's reports and store the result level."""
    from travian.modules.dead_farm_catapult import (
        _resolve_report_url,
        parse_catapult_battle_report_html,
    )

    result = {"checked": 0, "resolved": 0, "errors": []}
    if page is None:
        return result
    base = server.rstrip("/")
    for m in missions:
        tvid = int(m["target_village_id"])
        sent_at = float(m.get("sent_at") or 0.0)
        result["checked"] += 1
        candidates: list[dict[str, Any]] = []
        for n in range(1, 3):
            url = f"{base}/report/overview?villageId={tvid}" + (f"&page={n}" if n > 1 else "")
            try:
                _goto(page, url)
                candidates.extend(page.evaluate(OVERVIEW_JS) or [])
            except Exception as exc:
                result["errors"].append(f"overview {tvid}: {type(exc).__name__}: {exc}")
                break
        opened = 0
        for row in candidates:
            if opened >= per_target_limit:
                break
            title = str(row.get("text") or "")
            if re.search(r"搶奪|偵察|raid|scout", title, re.I):
                continue
            rid = str(row.get("report_id") or "").strip()
            if not rid:
                continue
            opened += 1
            try:
                _goto(page, _resolve_report_url(base, str(row.get("href") or ""), report_id=rid))
                html = page.evaluate(REPORT_HTML_JS) or ""
                battle = parse_catapult_battle_report_html(html)
            except Exception as exc:
                result["errors"].append(f"demolish_report {rid}: {type(exc).__name__}: {exc}")
                continue
            wanted = str(m.get("building_type") or "")
            outcome = next((o for o in battle.outcomes if o.building_type == wanted), None)
            if outcome is None:
                if battle.has_catapults or battle.has_rams:
                    # Landed, but the report shows no hit on the target building.
                    if battle.sword_color == "red" or battle.has_defenders:
                        store.complete_catapult_mission(server, target_village_id=tvid, building_type=wanted, status="failed_defenders", report_id=rid, now=now)
                        result["resolved"] += 1
                        break
                continue
            level = 0 if outcome.destroyed or outcome.target_missing else int(outcome.new_level or 0)
            store.complete_catapult_mission(
                server, target_village_id=tvid, building_type=wanted,
                result_level=level, status="completed", report_id=rid, now=now,
            )
            result["resolved"] += 1
            break
        _ = sent_at
    return result
