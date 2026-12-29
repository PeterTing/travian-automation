"""Unified read-only troop snapshot for all Travian planners.

Single source of truth per village:
- total: /village/statistics/troops (all owned troops: home + away + in transit)
- home:  rally point /building?id=16&tt=1&filter=3 own troops in the village
         (own troops currently in the village, excluding reinforcements)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import re
import time
from typing import Any
from urllib.parse import urljoin


# Travian T4.6 unit icon class prefix -> tribe id
# u1..u10 Romans (1), u11..u20 Teutons (2), u21..u30 Gauls (3),
# u51..u60 Huns (6), u61..u70 Egyptians (7), u71..u80 Spartans (8)
_UNIT_BLOCK_TO_TRIBE = {
    0: 1,  # u1..u10
    1: 2,  # u11..u20
    2: 3,  # u21..u30
    5: 6,  # u51..u60
    6: 7,  # u61..u70
    7: 8,  # u71..u80
}

_NEWDID_RE = re.compile(r"newdid=(\d+)")
_UNIT_CLASS_RE = re.compile(r"^u(\d+)$")


@dataclass
class TroopSnapshot:
    total: dict[int, dict[str, int]] = field(default_factory=dict)
    home: dict[int, dict[str, int]] = field(default_factory=dict)
    tribes: dict[int, int] = field(default_factory=dict)
    fetched_at: float = 0.0

    def total_for(self, village_id: int | str) -> dict[str, int]:
        try:
            vid = int(village_id)
        except (TypeError, ValueError):
            return {}
        return {u: int(c) for u, c in (self.total.get(vid) or {}).items() if int(c or 0) > 0}

    def home_for(self, village_id: int | str) -> dict[str, int]:
        try:
            vid = int(village_id)
        except (TypeError, ValueError):
            return {}
        return {u: int(c) for u, c in (self.home.get(vid) or {}).items() if int(c or 0) > 0}

    def away_for(self, village_id: int | str) -> dict[str, int]:
        tot = self.total_for(village_id)
        hm = self.home_for(village_id)
        return {u: max(0, int(c) - int(hm.get(u, 0))) for u, c in tot.items() if int(c) - int(hm.get(u, 0)) > 0}

    def tribe_for(self, village_id: int | str) -> int | None:
        try:
            vid = int(village_id)
        except (TypeError, ValueError):
            return None
        return self.tribes.get(vid)


class _StatsTroopsParser(HTMLParser):
    """Stdlib HTML parser for /village/statistics/troops (table#troops)."""

    def __init__(self) -> None:
        super().__init__()
        self.in_table = False
        self.table_depth = 0
        self.in_tr = False
        self.in_cell = False
        self.current_row_cells: list[str] = []
        self.current_row_href: str | None = None
        self.current_row_imgs: list[list[str]] = []
        self.current_cell_parts: list[str] = []
        self.tables: list[list[dict[str, Any]]] = []
        self._cur_table_rows: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = dict(attrs)
        if tag == "table":
            tid = (amap.get("id") or "").strip()
            tcls = (amap.get("class") or "").split()
            if not self.in_table and (tid == "troops" or "troops" in tcls):
                self.in_table = True
                self.table_depth = 1
                self._cur_table_rows = []
                return
            if self.in_table:
                self.table_depth += 1
                return
        if not self.in_table:
            return
        if tag == "tr":
            self.in_tr = True
            self.current_row_cells = []
            self.current_row_href = None
            self.current_row_imgs = []
        elif tag in ("td", "th") and self.in_tr:
            self.in_cell = True
            self.current_cell_parts = []
        elif tag == "a" and self.in_cell and self.current_row_href is None:
            href = amap.get("href")
            if href and "newdid=" in href:
                self.current_row_href = href
        elif tag == "img" and self.in_cell:
            cls = (amap.get("class") or "").split()
            if cls:
                self.current_row_imgs.append(cls)

    def handle_endtag(self, tag: str) -> None:
        if not self.in_table:
            return
        if tag == "table":
            self.table_depth -= 1
            if self.table_depth <= 0:
                self.in_table = False
                self.tables.append(self._cur_table_rows)
                self._cur_table_rows = []
        elif tag in ("td", "th") and self.in_cell:
            self.in_cell = False
            self.current_row_cells.append("".join(self.current_cell_parts).strip())
        elif tag == "tr" and self.in_tr:
            self.in_tr = False
            self._cur_table_rows.append({
                "cells": self.current_row_cells,
                "href": self.current_row_href,
                "imgs": self.current_row_imgs,
            })

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self.current_cell_parts.append(data)


def parse_statistics_troops_html(html: str) -> tuple[dict[int, dict[str, int]], dict[int, int]]:
    """Parse /village/statistics/troops HTML into (totals_by_village, tribes_by_village)."""
    parser = _StatsTroopsParser()
    parser.feed(html or "")
    totals: dict[int, dict[str, int]] = {}
    tribes: dict[int, int] = {}

    for rows in parser.tables:
        if not rows:
            continue
        cols: list[str] = []
        table_tribe: int | None = None
        for row in rows:
            if row["imgs"] and not cols:
                for cls_list in row["imgs"]:
                    unit_tok = next((c for c in cls_list if _UNIT_CLASS_RE.match(c)), None)
                    if unit_tok:
                        code = int(unit_tok[1:])
                        idx = ((code - 1) % 10) + 1
                        cols.append(f"t{idx}")
                        if table_tribe is None:
                            table_tribe = _UNIT_BLOCK_TO_TRIBE.get((code - 1) // 10)
                    elif "uhero" in cls_list:
                        cols.append("t11")
                continue
            href = row.get("href")
            if not href or not cols:
                continue
            m = _NEWDID_RE.search(href)
            if not m:
                continue
            vid = int(m.group(1))
            cells = row["cells"]
            # cells[0] is village name; cells[1:] correspond to cols
            vmap: dict[str, int] = {}
            for idx, col in enumerate(cols):
                c_pos = idx + 1
                if c_pos >= len(cells):
                    break
                digits = re.sub(r"[^0-9]", "", cells[c_pos])
                val = int(digits) if digits else 0
                if val > 0:
                    vmap[col] = val
            totals[vid] = vmap
            if table_tribe is not None:
                tribes[vid] = table_tribe

    return totals, tribes


def parse_viewdata_home_troops(view_data: dict[str, Any]) -> dict[int, dict[str, int]]:
    """Extract per-village ownTroopsAtTown from farm list page viewData JSON."""
    out: dict[int, dict[str, int]] = {}
    fls = ((view_data or {}).get("ownPlayer") or {}).get("farmLists") or []
    for fl in fls:
        ov = fl.get("ownerVillage") or {}
        vid = ov.get("id")
        if vid is None:
            continue
        try:
            vid_int = int(vid)
        except (TypeError, ValueError):
            continue
        if vid_int in out:
            continue
        units = ((ov.get("troops") or {}).get("ownTroopsAtTown") or {}).get("units") or {}
        if not isinstance(units, dict):
            continue
        out[vid_int] = {
            str(u): max(0, int(c or 0))
            for u, c in units.items()
            if int(c or 0) > 0
        }
    return out


def read_viewdata_home_troops(page) -> dict[int, dict[str, int]]:
    """Read ownTroopsAtTown for all villages from the currently loaded farm-list page."""
    try:
        raw = page.evaluate(
            """() => {
                const script = [...document.scripts]
                    .map((node) => node.textContent || "")
                    .find((text) => text.includes('"farmLists"'));
                if (!script) return {};
                const marker = "viewData: ";
                const start = script.indexOf(marker);
                if (start < 0) return {};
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
                const out = {};
                for (const fl of (data.ownPlayer && data.ownPlayer.farmLists) || []) {
                    const ov = fl && fl.ownerVillage;
                    if (!ov || ov.id == null || out[ov.id]) continue;
                    const units = ov.troops && ov.troops.ownTroopsAtTown && ov.troops.ownTroopsAtTown.units;
                    if (units && typeof units === "object") out[String(ov.id)] = units;
                }
                return out;
            }"""
        )
    except Exception:
        return {}
    out: dict[int, dict[str, int]] = {}
    if isinstance(raw, dict):
        for k, units in raw.items():
            try:
                vid = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(units, dict):
                out[vid] = {str(u): max(0, int(c or 0)) for u, c in units.items() if int(c or 0) > 0}
    return out


def fetch_statistics_troops(page, *, timeout_ms: int = 15_000) -> tuple[dict[int, dict[str, int]], dict[int, int]]:
    """Fetch /village/statistics/troops in-band via page.request.get without navigating."""
    try:
        base_url = getattr(page, "url", "") or ""
        if not base_url or not base_url.startswith("http"):
            return {}, {}
        url = urljoin(base_url, "/village/statistics/troops")
        resp = page.request.get(url, timeout=timeout_ms)
        if not resp or not getattr(resp, "ok", False):
            status = getattr(resp, "status", None) if resp else None
            print(f"troop_snapshot: statistics fetch failed status={status}", flush=True)
            return {}, {}
        html = resp.text()
        totals, tribes = parse_statistics_troops_html(html)
        if not totals:
            print(f"troop_snapshot: statistics page parsed 0 villages html_len={len(html or '')}", flush=True)
        return totals, tribes
    except Exception as exc:
        print(f"troop_snapshot: statistics fetch error {type(exc).__name__}: {exc}", flush=True)
        return {}, {}


def fetch_troop_snapshot(
    page,
    *,
    home_override: dict[int, dict[str, int]] | None = None,
    timeout_ms: int = 15_000,
    rally_villages=None,
) -> TroopSnapshot:
    """Build a single TroopSnapshot: statistics totals + rally-point filter=3 own troops home."""
    totals, tribes = fetch_statistics_troops(page, timeout_ms=timeout_ms)
    home = dict(home_override) if home_override is not None else read_viewdata_home_troops(page)
    if rally_villages is not None and totals:
        home = fetch_rally_home(page, rally_villages, timeout_ms=timeout_ms)
    snap = TroopSnapshot(
        total=totals,
        home=home,
        tribes=tribes,
        fetched_at=time.time(),
    )
    if snap.total:
        from travian.modules import troop_ledger
        try:
            troop_ledger.save_snapshot(snap)
        except Exception as exc:
            print(f"troop_snapshot: persist failed {type(exc).__name__}: {exc}", flush=True)
    return snap


class _RallyHomeParser(HTMLParser):
    """Read only the village's own troops stationed in the village itself (filter=3)."""

    def __init__(self, village_id: int):
        super().__init__(convert_charrefs=True)
        self.village_id = int(village_id)
        self.active = False
        self.seen = False
        self.found = False
        self.headline = False
        self.head = ""
        self.columns: list[str] = []
        self.column: str | None = None
        self.count_cell = False
        self.count_text = ""
        self.counts: list[int] = []
        self.result: dict[str, int] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "table" and "troop_details" in cls:
            self.active = True
            self.seen = True
            self.head = ""
            self.columns = []
            self.counts = []
            self.here = str(a.get("data-did")) == str(self.village_id) and str(a.get("data-ort")) == str(self.village_id)
        elif self.active:
            if tag == "td" and "troopHeadline" in cls:
                self.headline = True
            elif tag == "td" and "uniticon" in cls:
                self.column = next((c for c in cls if re.fullmatch(r"t\d+", c)), "")
                self.columns.append(self.column)
            elif tag == "td" and "unit" in cls:
                self.count_cell = True
                self.count_text = ""

    def handle_endtag(self, tag):
        if not self.active:
            return
        if tag == "td":
            self.headline = False
            if self.count_cell:
                digits = re.sub(r"[^0-9]", "", self.count_text)
                self.counts.append(int(digits or 0))
                self.count_cell = False
        elif tag == "table":
            own = self.head.strip().lower() in ("自軍", "自军", "own troops", "eigene truppen", "самотній")
            if self.here and own and len(self.columns) == len(self.counts):
                self.found = True
                for u, n in zip(self.columns, self.counts):
                    if u and u != "t11" and n > 0:
                        self.result[u] = self.result.get(u, 0) + n
            self.active = False

    def handle_data(self, data):
        if self.active:
            if self.headline:
                self.head += data
            if self.count_cell:
                self.count_text += data


def parse_rally_home_html(html: str, village_id: int) -> dict[str, int] | None:
    parser = _RallyHomeParser(village_id)
    parser.feed(html or "")
    if parser.found:
        return parser.result
    # A rally-point page for this village with no own-troops table means none are home.
    m = re.search(r'class="listEntry village active"[^>]*data-did="(\d+)"', html or "")
    if m and int(m.group(1)) == int(village_id) and "rallyPointOverviewContainer" in html:
        if not any(True for _ in re.finditer(r">\s*(自軍|自军|Own troops)\s*<", html)):
            return {}
    return None


def fetch_rally_home(page, village_ids, *, timeout_ms: int = 15_000) -> dict[int, dict[str, int]]:
    """Read own troops at home from each village's rally point, filter=3."""
    out: dict[int, dict[str, int]] = {}
    base = getattr(page, "url", "") or ""
    if not isinstance(base, str) or not base.startswith("http"):
        return out
    original = None
    try:
        original = page.evaluate("""() => {
            const v=document.querySelector('.listEntry.village.active');
            return v ? v.getAttribute('data-did') : null;
        }""")
    except Exception:
        original = None
    try:
        for vid in sorted({int(v) for v in village_ids}):
            try:
                url = urljoin(base, f"/building?id=16&tt=1&filter=3&newdid={vid}")
                resp = page.request.get(url, timeout=timeout_ms)
                parsed = parse_rally_home_html(resp.text(), vid) if resp and getattr(resp, "ok", False) else None
                if parsed is None:
                    print(f"troop_snapshot: rally home unread village={vid}", flush=True)
                else:
                    out[vid] = parsed
            except Exception as exc:
                print(f"troop_snapshot: rally home error village={vid} {type(exc).__name__}", flush=True)
    finally:
        # Restore the session's previous village without changing the displayed page.
        if original and str(original).isdigit() and out:
            try:
                page.request.get(urljoin(base, f"/building?id=16&tt=1&filter=3&newdid={int(original)}"), timeout=timeout_ms)
            except Exception:
                pass
    return out
