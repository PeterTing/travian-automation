"""Two-stage dead-farm scouting state machine, report parser, and inactive list planner.

Wave 1: Scout defenses + troops.
Wave 2: Only if 0 scout losses AND 0 defenders, scout resources + troops.
Scout-failed targets are routed to a single dedicated inactive farm list
(e.g. auto-dead-failed, all slots inactive) with a configurable re-scout cooldown.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser

from travian.modules.dead_farm_map import DeadFarmStore, field_id_to_coords

STATE_CANDIDATE = "candidate"
STATE_SCOUT_DEF_QUEUED = "scout_def_queued"
STATE_SCOUT_RES_QUEUED = "scout_res_queued"
STATE_SCOUTED_READY = "scouted_ready"
STATE_SCOUT_FAILED_INACTIVE = "scout_failed_inactive"
STATE_EXCLUDED = "excluded"
STATE_PROBE_PENDING = "probe_pending"
STATE_ACTIVE = "active"
STATE_PAUSED_UNPROFITABLE = "paused_unprofitable"

SCOUT_MODE_DEFENSE = "defense"
SCOUT_MODE_RESOURCES = "resources"
SCOUT_MODE_NON_SCOUT = "non_scout"
_SCOUT_UNIT_SLOTS = frozenset({"t3", "t4"})
_BOUNTY_INDICATOR_RE = re.compile(r"(?:\b(?:bounty|booty|carry)\b|掠奪|掠夺)", re.IGNORECASE)

_WALL_PATTERNS = (
    re.compile(
        r"(?:city wall|earth wall|palisade|stone wall|makeshift wall|defensive wall|wall|"
        r"城[牆墙墻]|土[牆墙墻]|木[牆墙墻]|木[柵栅][欄栏]?|石[牆墙墻]|"
        r"[臨临][時时](?:的|城)?[牆墙墻]|防[禦御][牆墙墻])\s*(?:level|lv\.?|等級|等级)?\s*(\d+)",
        re.IGNORECASE,
    ),
)
_RESIDENCE_PATTERNS = (
    re.compile(r"(?:residence|行宮|行宫)\s*(?:level|lv\.?|等級|等级)?\s*(\d+)", re.IGNORECASE),
)
_PALACE_PATTERNS = (
    re.compile(r"(?:palace|皇宮|皇宫)\s*(?:level|lv\.?|等級|等级)?\s*(\d+)", re.IGNORECASE),
)
_COMMAND_CENTER_PATTERNS = (
    re.compile(r"(?:command center|指揮中心|指挥中心)\s*(?:level|lv\.?|等級|等级)?\s*(\d+)", re.IGNORECASE),
)
_CRANNY_PATTERNS = (
    re.compile(r"(?:cranny|山洞|藏兵洞)[^0-9]{0,20}(?:level|lvl|lv\.?|等級|等级)?\s*(\d+)", re.IGNORECASE),
)
_NO_DEFENSE_PATTERN = re.compile(
    r"no defensive buildings|沒有防禦建築|没有防御建筑|無防禦建築|无防御建筑",
    re.IGNORECASE,
)

# Travian T4.6 canonical building GIDs appearing in report icon classes (building_small tribeX type{gid}).
_BUILDING_GID_TO_FIELD: dict[str, str] = {
    "type25": "residence_level",
    "type26": "palace_level",
    "type31": "wall_level",       # Roman / Natars City Wall (城牆)
    "type32": "wall_level",       # Teuton Earth Wall (土牆)
    "type33": "wall_level",       # Gaul Palisade (木牆)
    "type42": "wall_level",       # Egyptian Stone Wall (石墻)
    "type43": "wall_level",       # Hun Makeshift Wall (臨時的墻)
    "type44": "command_center_level",
    "type47": "wall_level",       # Spartan Defensive Wall (防禦牆)
}


@dataclass(frozen=True)
class ParsedScoutReport:
    scout_type: str  # "defense" | "resources" | "both" | "failed" | "non_scout"
    scout_sent: int
    scout_lost: int
    has_defenders: bool
    defender_unknown: bool
    defenders: dict[str, int] = field(default_factory=dict)
    wall_level: int | None = None
    residence_level: int | None = None
    palace_level: int | None = None
    command_center_level: int | None = None
    wood: int | None = None
    clay: int | None = None
    iron: int | None = None
    crop: int | None = None
    total_resources: int | None = None
    cranny_level: int | None = None
    cranny_capacity: int | None = None
    lootable_resources: int | None = None
    target_x: int | None = None
    target_y: int | None = None
    target_field_id: int | None = None
    report_id: str | None = None


@dataclass(frozen=True)
class ScoutAction:
    village_id: int
    x: int
    y: int
    mode: str  # "defense" | "resources"


@dataclass(frozen=True)
class ScoutTransition:
    village_id: int
    previous_state: str
    new_state: str
    next_scout_mode: str | None
    farm_list_name: str
    slot_active: bool
    fail_reason: str | None = None


@dataclass(frozen=True)
class FarmListSlotAction:
    action: str  # "ensure_inactive" | "move_to_failed_inactive"
    village_id: int
    x: int
    y: int
    target_list: str
    previous_list: str | None
    active: bool  # Always False in Phase 1


def _parse_int_token(text: str) -> int | None:
    cleaned = text.strip().replace(",", "").replace(".", "").replace("\u202c", "").replace("\u202d", "")
    cleaned = re.sub(r"\s+", "", cleaned)
    if cleaned.isdigit():
        return int(cleaned)
    return None


class _ScoutReportHTMLParser(HTMLParser):
    """Lightweight stdlib HTML parser for Travian T4.6 scout report tables & info blocks."""

    def __init__(self) -> None:
        super().__init__()
        self.section: str | None = None  # "attacker" | "defender" | None
        self.section_depth: int = 0
        self.last_role: str | None = None  # modern T4.6 sibling <div class="role attacker/defender">
        self.in_units_tbody = False
        self.in_tr = False
        self.in_cell = False
        self.cell_buf: list[str] = []
        self.current_row: list[str] = []
        self.current_row_class: str = ""
        self.attacker_rows: list[tuple[str, list[str]]] = []
        self.defender_rows: list[tuple[str, list[str]]] = []
        self.attacker_links: list[str] = []
        self.defender_links: list[str] = []
        self.all_map_links: list[str] = []
        self.resources: dict[str, int] = {}
        self._capture_res_key: str | None = None
        self._pending_res_key: str | None = None
        self._res_buf: list[str] = []
        self.text_chunks: list[str] = []
        self.in_infos_tbody = False
        self.saw_infos_resource = False
        self.buildings: dict[str, int] = {}
        self._pending_bldg_key: str | None = None
        self._capture_bldg_key: str | None = None
        self._bldg_buf: list[str] = []

    def _active_role(self) -> str | None:
        return self.section or self.last_role

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        el_id = attr_map.get("id", "")
        role = attr_map.get("role", "")
        combined = f"{el_id} {cls} {role}".lower()

        _void_tags = {
            "area", "base", "br", "col", "embed", "hr", "img",
            "input", "link", "meta", "param", "source", "track", "wbr",
        }
        if tag in {"table", "div"} and ("attacker" in combined or "defender" in combined):
            if "attacker" in combined:
                self.section = "attacker"
                self.section_depth = 1
                self.last_role = "attacker"
            elif "defender" in combined:
                self.section = "defender"
                self.section_depth = 1
                self.last_role = "defender"
        elif self.section is not None and tag not in _void_tags:
            self.section_depth += 1

        if tag == "tbody":
            cls_low = cls.lower()
            if "units" in cls_low:
                self.in_units_tbody = True
            if "infos" in cls_low.split():
                self.in_infos_tbody = True

        if tag == "a":
            href = attr_map.get("href", "")
            if href and any(tok in href for tok in ("/map?d=", "karte.php", "position_details")):
                if href not in self.all_map_links:
                    self.all_map_links.append(href)
                cur = self._active_role()
                if cur == "defender":
                    self.defender_links.append(href)
                elif cur == "attacker":
                    self.attacker_links.append(href)

        active = self._active_role()
        if tag == "tr" and active is not None:
            self.in_tr = True
            self.current_row = []
            self.current_row_class = (f"{cls} {'units_row' if self.in_units_tbody else ''}").strip().lower()
        elif tag in {"td", "th"} and self.in_tr:
            self.in_cell = True
            self.cell_buf = []
        elif tag == "i" and self.in_cell:
            # T4.6 labels the troop / casualty rows with an icon whose name is only in
            # title/class (troopCount_small "軍隊", troopDead_small "傷亡"), not in cell text.
            icon_cls = cls.lower()
            title = attr_map.get("title", "")
            if "troopdead" in icon_cls or "casualt" in icon_cls:
                self.cell_buf.append(" casualties ")
            elif "troopcount" in icon_cls:
                self.cell_buf.append(" troops ")
            elif title and not self.cell_buf:
                self.cell_buf.append(f" {title} ")

        res_attr = attr_map.get("data-resource", "").lower()
        cls_tokens = set(cls.lower().split())
        if res_attr in {"wood", "clay", "iron", "crop"}:
            self._capture_res_key = res_attr
            self._res_buf = []
            if self.in_infos_tbody:
                self.saw_infos_resource = True
        elif tag == "i":
            if "type23" in cls_tokens:
                self._pending_res_key = "cranny_capacity"
            elif "carry" in cls_tokens:
                self._pending_res_key = "lootable_resources"
            elif "building_small" in cls_tokens:
                for gid_tok, field_name in _BUILDING_GID_TO_FIELD.items():
                    if gid_tok in cls_tokens:
                        self._pending_bldg_key = field_name
                        break
            else:
                for token, key in (
                    ("lumber", "wood"),
                    ("wood", "wood"),
                    ("clay", "clay"),
                    ("iron", "iron"),
                    ("crop", "crop"),
                    ("r1", "wood"),
                    ("r2", "clay"),
                    ("r3", "iron"),
                    ("r4", "crop"),
                ):
                    if token in cls_tokens:
                        self._pending_res_key = key
                        if self.in_infos_tbody:
                            self.saw_infos_resource = True
                        break
        elif tag == "span" and "value" in cls_tokens and self._pending_res_key is not None:
            self._capture_res_key = self._pending_res_key
            self._pending_res_key = None
            self._res_buf = []
        elif tag == "span" and "value" in cls_tokens and self._pending_bldg_key is not None:
            self._capture_bldg_key = self._pending_bldg_key
            self._pending_bldg_key = None
            self._bldg_buf = []
        else:
            for code, key in (("r1", "wood"), ("r2", "clay"), ("r3", "iron"), ("r4", "crop")):
                if re.search(rf"\b{code}\b", cls.lower()):
                    self._capture_res_key = key
                    self._res_buf = []
                    break

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self.in_cell:
            self.in_cell = False
            self.current_row.append("".join(self.cell_buf).strip())
            self.cell_buf = []
        elif tag == "tbody":
            self.in_units_tbody = False
            self.in_infos_tbody = False
        if tag == "tr":
            self._pending_res_key = None
            self._pending_bldg_key = None
        if tag == "tr" and self.in_tr:
            self.in_tr = False
            active = self._active_role()
            if active == "attacker":
                self.attacker_rows.append((self.current_row_class, self.current_row))
            elif active == "defender":
                self.defender_rows.append((self.current_row_class, self.current_row))
            self.current_row = []
            self.current_row_class = ""

        if self._capture_res_key is not None and tag in {"span", "div", "td"}:
            val = _parse_int_token("".join(self._res_buf))
            if val is not None:
                self.resources[self._capture_res_key] = val
            self._capture_res_key = None
            self._res_buf = []

        if self._capture_bldg_key is not None and tag in {"span", "div", "td"}:
            nums = re.findall(r"\d+", "".join(self._bldg_buf))
            if nums:
                self.buildings[self._capture_bldg_key] = int(nums[-1])
            self._capture_bldg_key = None
            self._bldg_buf = []

        if self.section is not None:
            self.section_depth -= 1
            if self.section_depth <= 0:
                self.section = None
                self.section_depth = 0

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.text_chunks.append(data.strip())
        if self.in_cell:
            self.cell_buf.append(data)
        if self._capture_res_key is not None:
            self._res_buf.append(data)
        if self._capture_bldg_key is not None:
            self._bldg_buf.append(data)


def _extract_level(text: str, patterns: tuple[re.Pattern[str], ...]) -> int | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return int(match.group(1))
    return None


def _extract_troop_row_numbers(rows: list[tuple[str, list[str]]]) -> tuple[list[int], list[int], bool]:
    """Return (troops_counts, casualties_counts, has_unknown_question_marks)."""
    troops: list[int] = []
    casualties: list[int] = []
    has_unknown = False
    seen_troops = False

    for row_cls, cells in rows:
        if not cells:
            continue
        label = cells[0].lower()
        data_cells = cells[1:] if len(cells) > 1 else cells
        is_casualties = (
            "casualt" in label
            or "loss" in label
            or "陣亡" in label
            or "阵亡" in label
            or "傷亡" in label
            or "伤亡" in label
            or "損失" in label
            or "损失" in label
            or "casualt" in row_cls
            or "dead" in row_cls
        )
        is_troops = (
            "troop" in label
            or "unit" in label
            or "軍隊" in label
            or "军队" in label
            or "部隊" in label
            or "部队" in label
            or "units" in row_cls
        )
        is_units_row = "units_row" in row_cls
        if not is_casualties and not is_troops and not is_units_row:
            continue
        parsed: list[int] = []
        row_has_q = False
        for cell in data_cells:
            stripped = cell.strip()
            if "?" in stripped:
                has_unknown = True
                row_has_q = True
                continue
            num = _parse_int_token(stripped)
            if num is not None:
                parsed.append(num)
        if not parsed and not row_has_q:
            continue
        if is_casualties:
            casualties = parsed
            continue
        # Every troop row counts: a report can hold the village's own defender table and one
        # or more Reinforcement (援軍) tables, each a separate defender block. Sum them so a
        # reinforcement is never hidden behind the village's own (possibly empty) table.
        if not seen_troops:
            troops = list(parsed)
            seen_troops = True
        else:
            width = max(len(troops), len(parsed))
            troops = [
                (troops[i] if i < len(troops) else 0) + (parsed[i] if i < len(parsed) else 0)
                for i in range(width)
            ]

    return troops, casualties, has_unknown


def parse_scout_report_html(html: str, *, report_id: str | None = None, map_radius: int = 200) -> ParsedScoutReport:
    """Parse a Travian T4.6 scout report HTML snippet into structured intel."""
    parser = _ScoutReportHTMLParser()
    parser.feed(html)
    full_text = " ".join(parser.text_chunks)

    atk_troops, atk_losses, _ = _extract_troop_row_numbers(parser.attacker_rows)
    def_troops, _, def_unknown = _extract_troop_row_numbers(parser.defender_rows)

    attacker_units: dict[str, int] = {
        f"t{idx}": count for idx, count in enumerate(atk_troops, start=1) if count > 0
    }
    non_scout_attacker = bool(attacker_units) and (
        len(attacker_units) > 1 or any(u not in _SCOUT_UNIT_SLOTS for u in attacker_units)
    )
    scout_sent = sum(atk_troops)
    scout_lost = sum(atk_losses)

    defenders: dict[str, int] = {}
    for idx, count in enumerate(def_troops, start=1):
        if count > 0:
            defenders[f"t{idx}"] = count
    has_defenders = bool(defenders)

    wall_level = parser.buildings.get("wall_level")
    if wall_level is None:
        wall_level = _extract_level(full_text, _WALL_PATTERNS)
    residence_level = parser.buildings.get("residence_level")
    if residence_level is None:
        residence_level = _extract_level(full_text, _RESIDENCE_PATTERNS)
    palace_level = parser.buildings.get("palace_level")
    if palace_level is None:
        palace_level = _extract_level(full_text, _PALACE_PATTERNS)
    command_center_level = parser.buildings.get("command_center_level")
    if command_center_level is None:
        command_center_level = _extract_level(full_text, _COMMAND_CENTER_PATTERNS)

    no_defense_explicit = bool(_NO_DEFENSE_PATTERN.search(full_text))
    if no_defense_explicit:
        wall_level = 0 if wall_level is None else wall_level
        residence_level = 0 if residence_level is None else residence_level
        palace_level = 0 if palace_level is None else palace_level

    wood = parser.resources.get("wood")
    clay = parser.resources.get("clay")
    iron = parser.resources.get("iron")
    crop = parser.resources.get("crop")
    res_vals = [v for v in (wood, clay, iron, crop) if v is not None]
    total_resources = sum(res_vals) if res_vals else None
    cranny_capacity = parser.resources.get("cranny_capacity")
    lootable_resources = parser.resources.get("lootable_resources")
    if lootable_resources is None and cranny_capacity is not None and total_resources is not None:
        lootable_resources = sum(
            max(0, int(v) - int(cranny_capacity))
            for v in (wood, clay, iron, crop)
            if v is not None
        )

    has_defense_info = (
        no_defense_explicit
        or any(lvl is not None for lvl in (wall_level, residence_level, palace_level, command_center_level))
    )
    has_resource_info = total_resources is not None

    if non_scout_attacker or (
        not has_defense_info
        and not has_resource_info
        and _BOUNTY_INDICATOR_RE.search(full_text)
    ):
        scout_type = SCOUT_MODE_NON_SCOUT
    elif scout_sent > 0 and scout_lost >= scout_sent:
        scout_type = "failed"
        def_unknown = True
    elif has_defense_info and has_resource_info:
        scout_type = "both"
    elif has_resource_info:
        scout_type = SCOUT_MODE_RESOURCES
    else:
        scout_type = SCOUT_MODE_DEFENSE

    if (
        scout_type in {SCOUT_MODE_DEFENSE, "both"}
        and scout_sent > 0
        and scout_lost < scout_sent
        and not def_unknown
        and not (parser.saw_infos_resource and not has_resource_info)
    ):
        wall_level = 0 if wall_level is None else wall_level
        residence_level = 0 if residence_level is None else residence_level
        palace_level = 0 if palace_level is None else palace_level
        command_center_level = 0 if command_center_level is None else command_center_level

    cranny_level = _extract_level(full_text, _CRANNY_PATTERNS)
    target_x: int | None = None
    target_y: int | None = None
    target_field_id: int | None = None
    candidate_links = parser.defender_links or (parser.all_map_links[1:] if len(parser.all_map_links) >= 2 else parser.all_map_links)
    for href in candidate_links:
        m_xy = re.search(r"[?&]x=(-?\d+)&y=(-?\d+)", href)
        if m_xy:
            target_x, target_y = int(m_xy.group(1)), int(m_xy.group(2))
            break
        m_d = re.search(r"[?&]d=(\d+)", href)
        if m_d:
            target_field_id = int(m_d.group(1))
            target_x, target_y = field_id_to_coords(target_field_id, map_radius=map_radius)
            break

    return ParsedScoutReport(
        scout_type=scout_type,
        scout_sent=scout_sent,
        scout_lost=scout_lost,
        has_defenders=has_defenders,
        defender_unknown=def_unknown,
        defenders=defenders,
        wall_level=wall_level,
        residence_level=residence_level,
        palace_level=palace_level,
        command_center_level=command_center_level,
        wood=wood,
        clay=clay,
        iron=iron,
        crop=crop,
        total_resources=total_resources,
        cranny_level=cranny_level,
        cranny_capacity=cranny_capacity,
        lootable_resources=lootable_resources,
        target_x=target_x,
        target_y=target_y,
        target_field_id=target_field_id,
        report_id=report_id,
    )


# Hours a dispatched scout is assumed still outstanding (long round trips on this map).
SCOUT_INFLIGHT_HOURS = 30.0
# Short recheck window when the rally overview shows an outgoing scout of unknown mode
# (defense vs resources): avoids duplicate sends without stranding Wave 2 for 30h behind
# an overlapping defense scout.
SCOUT_OUTGOING_RECHECK_HOURS = 1.0


def scout_dispatch_deadline(ts: float, *, already_outgoing: bool) -> float:
    """Return next_scout_after deadline after a confirmed send or overview deferral."""
    hours = SCOUT_OUTGOING_RECHECK_HOURS if already_outgoing else SCOUT_INFLIGHT_HOURS
    return float(ts) + hours * 3600.0
# Back-off after a scout send that did not go out (e.g. target village no longer exists).
SCOUT_SEND_FAIL_BACKOFF_HOURS = 6.0
SCOUT_SEND_FAIL_BACKOFF_AFTER = 3
# Longer recheck interval for targets whose cranny fully hides their lootable resources
# (zero_haul_cranny / observation_cranny_gt_warehouse), avoiding daily defense+resource loops.
CRANNY_RESCOUT_COOLDOWN_HOURS = 168.0
# Longer recheck interval for red/yellow sword-locked targets that already have complete
# defense + resource intel, avoiding daily repeat defense scouts (e.g. 26|88, 4|29, -94|56, -82|69).
SWORD_LOCK_RESCOUT_COOLDOWN_HOURS = 168.0


def scout_outstanding(target: dict | None, ts: float) -> bool:
    """True while a dispatched scout for this queued target has not reported yet.

    next_scout_after on a queued target is the in-flight deadline (or a short send-fail
    backoff). Requeueing such a target with next_scout_after=None makes the dispatcher send
    a second scout before the first one reports (live -69|62: defense scouts reported at
    01:48, 03:18 and 04:30 on 2026-12-31 for one stale-intel requeue). Long cooldowns
    (beyond the in-flight deadline, e.g. 168h) are not an outstanding scout.
    """
    if not target:
        return False
    if str(target.get("state") or "") not in (STATE_SCOUT_DEF_QUEUED, STATE_SCOUT_RES_QUEUED):
        return False
    pending = target.get("next_scout_after")
    if pending is None:
        return False
    try:
        pending = float(pending)
    except (TypeError, ValueError):
        return False
    # The in-flight deadline is SCOUT_INFLIGHT_HOURS (30h) after dispatch; a 24h bound treated
    # every fresh dispatch as a cooldown, so the requeue still re-sent scouts every ~67 minutes.
    horizon = max(SCOUT_INFLIGHT_HOURS, SCOUT_SEND_FAIL_BACKOFF_HOURS, SCOUT_OUTGOING_RECHECK_HOURS) * 3600.0 + 300.0
    return float(ts) < pending <= float(ts) + horizon


def is_cranny_hold_reason(reason: str | None) -> bool:
    r = str(reason or "")
    return r.startswith("zero_haul_cranny") or r.startswith("observation_cranny_gt_warehouse")


def is_sword_lock_reason(reason: str | None) -> bool:
    return str(reason or "").startswith(("raid_red_sword", "raid_yellow_sword"))


def has_complete_defense_intel(target: dict | None) -> bool:
    if not target:
        return False
    return target.get("wall_level") is not None and any(
        target.get(c) is not None
        for c in ("residence_level", "palace_level", "command_center_level")
    )


def cranny_rescout_cooldown_seconds(rescout_cooldown_hours: float = 24.0) -> float:
    return max(1.0, float(rescout_cooldown_hours), CRANNY_RESCOUT_COOLDOWN_HOURS) * 3600.0


def sword_lock_rescout_cooldown_seconds(rescout_cooldown_hours: float = 24.0) -> float:
    return max(1.0, float(rescout_cooldown_hours), SWORD_LOCK_RESCOUT_COOLDOWN_HOURS) * 3600.0


def plan_next_scouts(
    store: DeadFarmStore,
    server: str,
    *,
    now: float | None = None,
    limit: int = 20,
    excluded_coords: set[tuple[int, int]] | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    excluded_players: str | list[str] | tuple[str, ...] | set[str] | None = None,
    locked_player_ids: set[int] | None = None,
    locked_coords: set[tuple[int, int]] | None = None,
) -> list[ScoutAction]:
    """Select targets needing Wave 1 (defense) or Wave 2 (resources) scouting.

    Villages of players under an active troop lockout (player_troop_lockouts) are never
    scouted: the whole player is paused, so re-scouting only wastes scouts and produces
    repeat troop incidents.
    """
    ts = time.time() if now is None else float(now)
    excl = {(int(cx), int(cy)) for cx, cy in (excluded_coords or set())}
    locked_pids = {int(p) for p in (locked_player_ids or set())}
    locked_xy = {(int(cx), int(cy)) for cx, cy in (locked_coords or set())}
    actions: list[ScoutAction] = []
    targets = store.list_targets(server)

    def _demolition_scout_rank(target: dict) -> int:
        state = str(target.get("state") or "")
        if state not in (STATE_SCOUT_DEF_QUEUED, "scout_res_queued"):
            return 2
        standing = (
            int(target.get("wall_level") or 0) > 0
            or int(target.get("residence_level") or 0) > 0
            or int(target.get("palace_level") or 0) > 0
            or int(target.get("command_center_level") or 0) > 0
        )
        return 0 if standing else 1

    # Queued defense intel for a standing wall/residence must not starve behind
    # lower village_id candidates. Those queued states are also ineligible for
    # catapults until the scout returns, so demolition stalls (live -148|-77).
    def _demolition_scout_key(target: dict) -> tuple:
        rank = _demolition_scout_rank(target)
        # Within the same rank, oldest defense intel first. Sorting by village_id
        # left high-id standing walls such as -148|-77 behind newer scouts.
        try:
            last = float(target.get("last_scout_at") or 0.0)
        except (TypeError, ValueError):
            last = 0.0
        return (rank, last)

    targets = sorted(targets, key=_demolition_scout_key)

    for target in targets:
        if len(actions) >= limit:
            break
        state = target["state"]
        vid = int(target["village_id"])
        x, y = int(target["x"]), int(target["y"])
        if (x, y) in excl:
            continue
        if locked_pids or locked_xy:
            try:
                tpid = int(target.get("player_id") or 0)
            except (TypeError, ValueError):
                tpid = 0
            if (tpid and tpid in locked_pids) or (x, y) in locked_xy:
                continue
        if excluded_alliances or excluded_players:
            from travian.modules.dead_farm_planner import is_target_excluded
            if is_target_excluded(target, excluded_alliances, excluded_players):
                continue

        if state == STATE_CANDIDATE:
            store.update_target(server, vid, state=STATE_SCOUT_DEF_QUEUED, updated_at=ts)
            actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_DEFENSE))
        elif state == STATE_SCOUT_DEF_QUEUED:
            # Re-dispatch defense scouts that were never actually sent (next_scout_after is None)
            # or whose in-flight deadline expired without a report; never duplicate while in flight.
            pending_until = target.get("next_scout_after")
            if pending_until is not None and ts < float(pending_until):
                continue
            actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_DEFENSE))
        elif state == STATE_SCOUT_RES_QUEUED:
            # A resource scout already on its way (or waiting for its report) must not be sent
            # again: next_scout_after holds the in-flight deadline set when it was dispatched.
            # next_scout_after is written ONLY after a scout was actually dispatched (in-flight
            # deadline) or as a send-failure backoff. NULL therefore means no resource scout is
            # outstanding: it was never sent (dispatch skipped/failed, per-cycle limit, or queued
            # before in-flight tracking existed) and must be dispatched now. Never infer an
            # in-flight scout from last_scout_at: that stranded never-sent targets for 30h.
            pending_until = target.get("next_scout_after")
            if pending_until is not None and ts < float(pending_until):
                continue
            actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_RESOURCES))
        elif state == STATE_SCOUT_FAILED_INACTIVE:
            reason = str(target.get("fail_reason") or "")
            if reason.startswith("observation_restarted"):
                continue
            if (
                is_sword_lock_reason(reason)
                and has_complete_defense_intel(target)
                and target.get("resources_json")
                and target.get("last_scout_at") is not None
                and ts < float(target["last_scout_at"]) + sword_lock_rescout_cooldown_seconds()
            ):
                continue
            next_after = target.get("next_scout_after")
            if next_after is not None and ts >= float(next_after):
                if (
                    is_cranny_hold_reason(reason)
                    and target.get("has_defenders") == 0
                    and (has_complete_defense_intel(target) or target.get("wall_level") is not None)
                ):
                    # Defense is already known clean; recheck resources directly without a 2-stage loop.
                    store.update_target(
                        server,
                        vid,
                        state=STATE_SCOUT_RES_QUEUED,
                        next_scout_after=None,
                        updated_at=ts,
                    )
                    actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_RESOURCES))
                else:
                    store.update_target(
                        server,
                        vid,
                        state=STATE_SCOUT_DEF_QUEUED,
                        next_scout_after=None,
                        updated_at=ts,
                    )
                    actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_DEFENSE))
        elif state in (STATE_SCOUTED_READY, STATE_ACTIVE) and target.get("wall_level") is None:
            # Target only ever got a resource scout (no passive-defense intel yet): queue a
            # non-disruptive defense scout so wall/residence/palace are learned before any downsizing.
            pending_until = target.get("next_scout_after")
            if pending_until is None or ts >= float(pending_until):
                actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_DEFENSE))
        elif state == STATE_SCOUTED_READY and target.get("has_defenders") == 0:
            _fr = str(target.get("fail_reason") or "").strip()
            _w = int(target.get("wall_level") or 0)
            _r = int(target.get("residence_level") or 0)
            _p = int(target.get("palace_level") or 0)
            if _w == 0 and _r == 0 and _p == 0 and _fr.startswith("observation_restarted"):
                # Demolished and clean: clear stale observation_restarted marker so target isn't stranded.
                store.update_target(server, vid, fail_reason=None, updated_at=ts)
            elif (_w > 0 or _r > 0 or _p > 0) and (
                "waiting" in str(target.get("farm_list_name") or "").lower()
                or _fr == "observation_wall_target"
            ):
                # Waiting/observation-wall target has standing buildings but catapult is blocked by
                # stale/missing defense intel (>72h): queue one fresh defense scout to unblock demolition.
                pending_until = target.get("next_scout_after")
                last_sc = float(target.get("last_scout_at") or 0.0)
                if (pending_until is None or ts >= float(pending_until)) and (ts - last_sc) >= 72.0 * 3600.0:
                    actions.append(ScoutAction(village_id=vid, x=x, y=y, mode=SCOUT_MODE_DEFENSE))

    return actions


def _has_fresh_resource_scout(
    store: DeadFarmStore,
    server: str,
    village_id: int,
    now_ts: float,
    rescout_cooldown_hours: float,
) -> bool:
    try:
        with store._connect() as conn:
            row = conn.execute(
                "SELECT MAX(created_at) FROM scout_reports "
                "WHERE server = ? AND village_id = ? AND scout_type IN ('resources', 'both')",
                (server, int(village_id)),
            ).fetchone()
    except Exception:
        return False
    if not row or not row[0]:
        return False
    return (float(now_ts) - float(row[0])) < max(1.0, float(rescout_cooldown_hours)) * 3600.0


def apply_scout_report(
    store: DeadFarmStore,
    server: str,
    village_id: int,
    report: ParsedScoutReport,
    *,
    now: float | None = None,
    rescout_cooldown_hours: float = 24.0,
    pending_list_name: str = "auto-dead-pending",
    failed_list_name: str = "auto-dead-failed",
) -> ScoutTransition:
    """Apply a parsed scout report and advance the 2-stage dead-farm state machine.

    Phase 1 invariant: slot_active ALWAYS stays False (no automatic raiding yet).
    """
    ts = time.time() if now is None else float(now)
    target = store.get_target(server, village_id)
    if target is None:
        raise KeyError(f"Unknown dead-farm target village_id={village_id} on {server}")

    prev_state = str(target["state"])
    if report.scout_type == SCOUT_MODE_NON_SCOUT:
        return ScoutTransition(
            village_id=village_id,
            previous_state=prev_state,
            new_state=prev_state,
            next_scout_mode=None,
            farm_list_name=str(target.get("farm_list_name") or pending_list_name),
            slot_active=bool(target.get("slot_active")),
            fail_reason="non_scout_report_ignored",
        )
    store.record_scout_report(
        server,
        village_id,
        scout_type=report.scout_type,
        scout_sent=report.scout_sent,
        scout_lost=report.scout_lost,
        has_defenders=report.has_defenders,
        defenders=report.defenders,
        wall_level=report.wall_level,
        residence_level=report.residence_level,
        palace_level=report.palace_level,
        command_center_level=report.command_center_level,
        wood=report.wood,
        clay=report.clay,
        iron=report.iron,
        crop=report.crop,
        total_resources=report.total_resources,
        report_id=report.report_id,
        created_at=ts,
    )

    fail_reason: str | None = None
    if report.scout_lost > 0:
        fail_reason = "scout_losses"
    elif report.has_defenders:
        fail_reason = "defenders_present"
    elif report.defender_unknown:
        fail_reason = "intel_unknown"

    if fail_reason is not None:
        next_after = ts + max(1.0, float(rescout_cooldown_hours)) * 3600.0
        store.update_target(
            server,
            village_id,
            state=STATE_SCOUT_FAILED_INACTIVE,
            farm_list_name=failed_list_name,
            slot_active=0,
            has_defenders=1 if report.has_defenders else 0,
            defender_summary_json=json.dumps(report.defenders, sort_keys=True),
            last_scout_at=ts,
            next_scout_after=next_after,
            fail_reason=fail_reason,
            updated_at=ts,
        )
        return ScoutTransition(
            village_id=village_id,
            previous_state=prev_state,
            new_state=STATE_SCOUT_FAILED_INACTIVE,
            next_scout_mode=None,
            farm_list_name=failed_list_name,
            slot_active=False,
            fail_reason=fail_reason,
        )

    cur_list_name = str(target.get("farm_list_name") or "").strip()
    already_placed = bool(cur_list_name) and cur_list_name.lower() not in {
        pending_list_name.lower(),
        failed_list_name.lower(),
    }
    preserved_list = cur_list_name if already_placed else pending_list_name
    preserved_active = int(target.get("slot_active") or 0) if already_placed else 0
    from travian.modules.observation_scout import is_cranny_blocked

    _new_loot_pos = (
        report.scout_type in {SCOUT_MODE_RESOURCES, "both"}
        and report.lootable_resources is not None
        and int(report.lootable_resources) > 0
    )
    keep_cranny_reason = is_cranny_blocked(target) and not _new_loot_pos
    prev_reason = str(target.get("fail_reason") or "")
    is_cranny_hold = keep_cranny_reason or prev_reason.startswith("zero_haul_cranny")
    is_sword_lock = prev_reason.startswith(("raid_red_sword", "raid_yellow_sword"))
    updates: dict = {
        "has_defenders": 0,
        "defender_summary_json": "{}",
        "last_scout_at": ts,
        "next_scout_after": None,
        "fail_reason": (prev_reason if is_cranny_hold else None),
        "slot_active": preserved_active,
        "farm_list_name": preserved_list,
        "updated_at": ts,
    }
    if report.wall_level is not None:
        updates["wall_level"] = report.wall_level
    if report.residence_level is not None:
        updates["residence_level"] = report.residence_level
    if report.palace_level is not None:
        updates["palace_level"] = report.palace_level
    if report.command_center_level is not None:
        updates["command_center_level"] = report.command_center_level

    if report.total_resources is not None:
        res_payload: dict[str, int] = {
            "wood": report.wood or 0,
            "clay": report.clay or 0,
            "iron": report.iron or 0,
            "crop": report.crop or 0,
            "total": report.total_resources,
        }
        if report.cranny_capacity is not None:
            res_payload["cranny"] = int(report.cranny_capacity)
        if report.lootable_resources is not None:
            res_payload["lootable"] = int(report.lootable_resources)
        updates["resources_json"] = json.dumps(res_payload, sort_keys=True)

    has_resource_intel = (
        report.scout_type in {SCOUT_MODE_RESOURCES, "both"}
        and report.total_resources is not None
    )
    if has_resource_intel and report.lootable_resources is not None and int(report.lootable_resources) <= 0:
        cooldown_until = ts + cranny_rescout_cooldown_seconds(rescout_cooldown_hours)
        new_state = STATE_SCOUT_FAILED_INACTIVE
        next_mode = None
        if not keep_cranny_reason:
            updates["fail_reason"] = f"zero_haul_cranny:{cooldown_until:.0f}"
        updates["next_scout_after"] = cooldown_until
        updates["farm_list_name"] = failed_list_name
        updates["slot_active"] = 0
    elif has_resource_intel:
        new_state = STATE_SCOUTED_READY
        next_mode = None
        if not keep_cranny_reason and prev_reason.startswith(("zero_haul_cranny", "observation_cranny_gt_warehouse")):
            updates["fail_reason"] = None
    elif (is_cranny_hold or is_sword_lock) and target.get("resources_json"):
        # A defense-only report on a cranny-held or sword-locked target that already has resource
        # intel must NOT chain into an immediate resource scout.
        cooldown_s = (
            cranny_rescout_cooldown_seconds(rescout_cooldown_hours)
            if is_cranny_hold
            else sword_lock_rescout_cooldown_seconds(rescout_cooldown_hours)
        )
        new_state = STATE_SCOUT_FAILED_INACTIVE
        next_mode = None
        updates["fail_reason"] = prev_reason
        updates["next_scout_after"] = ts + cooldown_s
        updates["farm_list_name"] = failed_list_name
        updates["slot_active"] = 0
    elif prev_state in {STATE_SCOUTED_READY, STATE_ACTIVE} and target.get("resources_json"):
        new_state = prev_state
        next_mode = None
    elif (
        report.scout_type in {SCOUT_MODE_DEFENSE, "both"}
        and target.get("resources_json")
        and _has_fresh_resource_scout(store, server, village_id, ts, max(float(rescout_cooldown_hours), 7 * 24.0))
    ):
        # Defense scout arrived and a fresh resource report already exists (e.g. observation
        # village 65|122): advance to scouted_ready instead of queueing a redundant res scout.
        new_state = STATE_SCOUTED_READY
        next_mode = None
    else:
        new_state = STATE_SCOUT_RES_QUEUED
        next_mode = SCOUT_MODE_RESOURCES

    updates["state"] = new_state
    if (
        not has_resource_intel
        and new_state == STATE_SCOUT_RES_QUEUED
        and prev_state == STATE_SCOUT_RES_QUEUED
        and target.get("next_scout_after") is not None
    ):
        # A defense-only report while the resource scout is still out must not clear its deadline.
        updates["next_scout_after"] = target.get("next_scout_after")
    elif (
        report.scout_type in {SCOUT_MODE_DEFENSE, "both"}
        and new_state in {STATE_SCOUTED_READY, STATE_ACTIVE}
        and (
            updates.get("wall_level", target.get("wall_level")) is None
            or all(
                updates.get(c, target.get(c)) is None
                for c in ("residence_level", "palace_level", "command_center_level")
            )
        )
    ):
        updates["next_scout_after"] = ts + max(1.0, float(rescout_cooldown_hours)) * 3600.0
    store.update_target(server, village_id, **updates)

    return ScoutTransition(
        village_id=village_id,
        previous_state=prev_state,
        new_state=new_state,
        next_scout_mode=next_mode,
        farm_list_name=str(updates.get("farm_list_name") or preserved_list),
        slot_active=bool(updates.get("slot_active", preserved_active)),
        fail_reason=updates.get("fail_reason"),
    )


def build_farm_list_sync_plan(
    store: DeadFarmStore,
    server: str,
    *,
    existing_slots: dict[int, tuple[str, bool]] | None = None,
    pending_list_name: str = "auto-dead-pending",
    failed_list_name: str = "auto-dead-failed",
) -> list[FarmListSlotAction]:
    """Build Phase 1 farm-list slot sync actions (all slots inactive).

    existing_slots maps village_id -> (current_list_name, is_active).
    Scout-failed targets are consolidated into failed_list_name with active=False.
    """
    current = existing_slots or {}
    actions: list[FarmListSlotAction] = []

    for target in store.list_targets(server):
        state = str(target["state"])
        if state == STATE_EXCLUDED:
            continue
        vid = int(target["village_id"])
        x, y = int(target["x"]), int(target["y"])
        desired_list = failed_list_name if state == STATE_SCOUT_FAILED_INACTIVE else pending_list_name
        existing = current.get(vid)

        if state == STATE_SCOUT_FAILED_INACTIVE:
            if existing is None or existing[0] != failed_list_name or existing[1]:
                actions.append(
                    FarmListSlotAction(
                        action="move_to_failed_inactive",
                        village_id=vid,
                        x=x,
                        y=y,
                        target_list=failed_list_name,
                        previous_list=(existing[0] if existing is not None else None),
                        active=False,
                    )
                )
        else:
            if existing is None or existing[0] != desired_list or existing[1]:
                actions.append(
                    FarmListSlotAction(
                        action="ensure_inactive",
                        village_id=vid,
                        x=x,
                        y=y,
                        target_list=desired_list,
                        previous_list=(existing[0] if existing is not None else None),
                        active=False,
                    )
                )

    return actions

