"""Unified read-only troop snapshot for all Travian planners.

Single source of truth per village:
- total: /village/statistics/troops (all owned troops: home + away + in transit)
- home:  farm list page viewData ownerVillage.troops.ownTroopsAtTown.units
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
) -> TroopSnapshot:
    """Build a single TroopSnapshot (statistics totals + viewData ownTroopsAtTown)."""
    totals, tribes = fetch_statistics_troops(page, timeout_ms=timeout_ms)
    home = dict(home_override) if home_override is not None else read_viewdata_home_troops(page)
    return TroopSnapshot(
        total=totals,
        home=home,
        tribes=tribes,
        fetched_at=time.time(),
    )


def non_oasis_tied_troops(
    farm_lists: list[dict[str, Any]],
    slots: list[dict[str, Any]],
    *,
    kinds: dict[str, str] | None = None,
) -> dict[int, dict[str, int]]:
    """Compute per-village troops currently tied to active non-oasis farm-list rows.

    For each active non-oasis slot with running waves > 0, accumulates troops[u] * running.
    """
    lid_to_vid: dict[str, int] = {}
    lid_is_oasis: dict[str, bool] = {}
    for fl in farm_lists or []:
        lid = fl.get("id")
        if lid is None:
            continue
        lid_s = str(lid)
        if fl.get("village_id") is not None:
            try:
                lid_to_vid[lid_s] = int(fl["village_id"])
            except (TypeError, ValueError):
                pass
        if kinds is not None and lid_s in kinds:
            lid_is_oasis[lid_s] = (kinds[lid_s] == "oasis")
        else:
            name = str(fl.get("name") or "").strip().lower()
            lid_is_oasis[lid_s] = any(
                tok in name for tok in ("oasis", "wood-crop", "iron-brick", "brick-iron", "brick-icon", "綠洲", "绿洲")
            )

    tied: dict[int, dict[str, int]] = {}
    for sl in slots or []:
        if not sl.get("active"):
            continue
        lid_s = str(sl.get("list_id") or "")
        if lid_is_oasis.get(lid_s, False):
            continue
        vid = sl.get("village_id")
        if vid is None:
            vid = lid_to_vid.get(lid_s)
        if vid is None:
            continue
        try:
            vid_int = int(vid)
        except (TypeError, ValueError):
            continue
        running = int(sl.get("running") or sl.get("running_attacks") or 0)
        if running <= 0:
            continue
        troops = sl.get("troops") or {}
        if not isinstance(troops, dict):
            continue
        vmap = tied.setdefault(vid_int, {})
        for u, c in troops.items():
            ci = int(c or 0)
            if ci > 0:
                vmap[str(u)] = vmap.get(str(u), 0) + ci * running
    return tied
