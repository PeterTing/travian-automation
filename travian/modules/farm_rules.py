"""Pure farm-list rules. No browser and no config file.

Oasis lists and other lists follow different rules:

* A list is an oasis list when its first row targets an oasis.
* Other lists: a yellow or red sword switches that one row off and sends one
  Telegram alert per report. Rows are never switched back on.
* Oasis lists: every row should be sent at least every 11 minutes. A red row,
  or a row that is off inside a list that is in use, first gets a clearing wave
  (200 clearing cavalry plus one of the slowest cavalry in that row), is switched
  on, and is sent right away. Until that follow-up wave has landed, an old red
  sword does not switch the row off again.
* Rows switched off by the game after an ownership change are left alone and
  reported once.
* A troop plan keeps the number of open oasis rows within what the troops at
  home can send every 11 minutes. Rows beyond that are switched off from the end,
  and switched back on a few at a time when troops grow.
"""

from __future__ import annotations

import math
import re
import time

from travian.modules.patrol import UNIT_FIELDS_PER_HOUR, sword_color, target_key

ROW_LIMIT_SECONDS = 11 * 60
# The list clock clicks every 9 to 10 minutes. The plan uses the middle.
PLAN_GAP_SECONDS = 570
GRACE_SLACK_SECONDS = 90
GRACE_MAX_SECONDS = 3 * 3600
OPEN_PER_ROUND = 2
REOPEN_HEADROOM = 0.05
PLAN_INTERVAL_SECONDS = 20 * 60
NOTE_KEEP_SECONDS = 7 * 24 * 3600
COOLDOWN_SECONDS = {
    "overdue": 30 * 60,
    "skipped": 30 * 60,
    "row_failed": 30 * 60,
    "clear_blocked": 60 * 60,
    "close_failed": 30 * 60,
    "unknown_list": 24 * 3600,
    "plan_unread": 6 * 3600,
}
CLEAR_COUNT = 200

# Clearing cavalry per tribe. Egyptians and Spartans do not clear.
CLEAR_UNIT = {
    3: "t4",  # Gaul Theutates Thunder
    7: "t4",  # Hun Steppe Rider
    1: "t5",  # Roman Equites Imperatoris
    2: "t6",  # Teuton Teutonic Knight
}
# Attack cavalry that can appear in a rainbow row. Scouts are left out.
CAVALRY = {
    1: ("t5", "t6"),
    2: ("t5", "t6"),
    3: ("t4", "t5", "t6"),
    6: ("t5", "t6"),
    7: ("t4", "t5", "t6"),
    8: ("t5", "t6"),
}
UNIT_LABEL = {
    1: {"t5": "帝國騎士", "t6": "將軍騎士"},
    2: {"t5": "聖騎士", "t6": "條頓騎士"},
    3: {"t4": "雷法", "t5": "德魯伊", "t6": "海頓"},
    6: {"t5": "安胡爾", "t6": "雷謝夫"},
    7: {"t4": "草原騎士", "t5": "馬弓手", "t6": "掠奪者"},
    8: {"t5": "艾爾皮達", "t6": "科林斯"},
}
COLOR_LABEL = {"red": "紅劍", "yellow": "黃劍", "green": "綠劍"}
OASIS_WORDS = re.compile(r"oasis|綠洲|绿洲", re.IGNORECASE)
_BIDI = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_COORD = re.compile(r"\(?\s*(-?\d+)\s*\|\s*(-?\d+)\s*\)?")


def unix_time(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 1_000_000_000 else None


def row_key(slot: dict) -> str:
    return target_key(slot["list_id"], slot["x"], slot["y"])


def position_link(server: str, x, y) -> str:
    return f"{server.rstrip('/')}/position_details.php?x={int(x)}&y={int(y)}"


def unit_label(tribe, unit) -> str:
    return (UNIT_LABEL.get(tribe) or {}).get(unit) or str(unit)


# ---------------------------------------------------------------- state


def normalize_rules(raw: dict | None) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    state = {}
    for name in ("row_sent", "grace", "closed", "ownership", "notified", "alerted", "planned_at"):
        value = raw.get(name)
        state[name] = dict(value) if isinstance(value, dict) else {}
    pending = raw.get("pending_alerts")
    state["pending_alerts"] = list(pending) if isinstance(pending, list) else []
    return state


def prune_rules(state: dict, now: float) -> None:
    for name in ("notified", "alerted"):
        state[name] = {
            key: stamp
            for key, stamp in state[name].items()
            if now - float(stamp or 0) < NOTE_KEEP_SECONDS
        }
    state["grace"] = {
        key: grace
        for key, grace in state["grace"].items()
        if now - float(grace.get("sent_at") or 0) < GRACE_MAX_SECONDS + NOTE_KEEP_SECONDS
    }


# ---------------------------------------------------------------- oasis test


def is_oasis_row(slot: dict) -> tuple[bool, str]:
    """Is this row's target an oasis, and why.

    Page data on this server leaves the target name empty for oases while villages
    carry a village or player name. A flag or type that says oasis wins first.
    """
    if slot.get("is_oasis") is True:
        return True, "flag"
    if "oasis" in str(slot.get("target_type") or "").lower():
        return True, "type"
    name = " ".join(
        str(slot.get(field) or "") for field in ("target_name", "village_name", "player_name")
    ).strip()
    if OASIS_WORDS.search(name):
        return True, "name"
    if name:
        return False, "name"
    if slot.get("is_oasis") is False:
        return False, "flag"
    return True, "blank-name"


def classify_list(rows: list) -> tuple[str, str]:
    """("oasis" | "farm" | "empty", reason) from the first row of the list."""
    ordered = sorted(rows, key=lambda slot: (slot.get("order") is None, slot.get("order") or 0))
    if not ordered:
        return "empty", "no rows"
    oasis, why = is_oasis_row(ordered[0])
    return ("oasis" if oasis else "farm"), why


# ---------------------------------------------------------------- ownership


def parse_ownership_notice(text: str) -> list[dict]:
    """Targets named in the notice about rows switched off after an ownership change."""
    if not text:
        return []
    clean = _BIDI.sub("", str(text)).replace("−", "-").replace("–", "-")
    for marker in ("：", ":"):
        if marker in clean:
            clean = clean.split(marker, 1)[1]
            break
    entries = []
    for part in re.split(r",|，|、|\n", clean):
        label = part.strip().strip("×").strip()
        if not label:
            continue
        match = _COORD.search(label)
        entry = {"label": label, "x": None, "y": None, "name": label}
        if match:
            entry["x"], entry["y"] = int(match.group(1)), int(match.group(2))
            entry["name"] = _COORD.sub("", label).strip()
        entries.append(entry)
    return entries


def ownership_match(slot: dict, entries: list[dict]) -> dict | None:
    note = str(slot.get("disabled_note") or "").lower()
    if "owner" in note:
        return {"label": note}
    try:
        point = (int(slot["x"]), int(slot["y"]))
    except (KeyError, TypeError, ValueError):
        point = None
    name = str(slot.get("target_name") or "").strip().lower()
    for entry in entries:
        if entry.get("x") is not None and point == (entry["x"], entry["y"]):
            return entry
        label = str(entry.get("name") or "").strip().lower()
        if entry.get("x") is None and len(label) >= 3 and name and (label == name or label in name):
            return entry
    return None


# ---------------------------------------------------------------- per row


def farm_row_action(slot: dict, state: dict) -> str:
    """Non-oasis row: "ownership", "skip", "close", or "ok"."""
    key = row_key(slot)
    if key in state["ownership"]:
        return "ownership"
    if not slot.get("active"):
        return "skip"
    if sword_color(slot.get("icon")) in {"yellow", "red"}:
        return "close"
    return "ok"


def grace_status(slot: dict, grace: dict | None, now: float) -> str:
    """"none", "waiting" (old swords are ignored), or "landed" (a new report exists)."""
    if not grace:
        return "none"
    arrive = unix_time(grace.get("arrive"))
    sent_at = float(grace.get("sent_at") or 0)
    if arrive is None:
        arrive = sent_at
    report_at = unix_time(slot.get("raid_at"))
    if report_at is not None and report_at >= arrive - GRACE_SLACK_SECONDS:
        return "landed"
    if now > arrive + GRACE_MAX_SECONDS:
        return "none"
    return "waiting"


def oasis_row_action(slot: dict, state: dict, now: float) -> str:
    """Oasis row decision.

    "ownership"   left alone, reported once
    "closed"      switched off earlier by a red sword after a clear; Peter decides
    "grace"       just reopened; old swords are ignored until the follow-up lands
    "close_red"   the follow-up wave also came back red: switch off and report
    "clear"       red sword on an open row: clear, then send
    "candidate"   off row inside a list in use: may be cleared and reopened
    "ok"          keep sending
    """
    key = row_key(slot)
    if key in state["ownership"]:
        return "ownership"
    color = sword_color(slot.get("icon"))
    if not slot.get("active"):
        closed = state["closed"].get(key) or {}
        if closed.get("reason") == "sword":
            return "closed"
        return "candidate"
    status = grace_status(slot, state["grace"].get(key), now)
    if status == "waiting":
        return "grace"
    if status == "landed":
        return "close_red" if color == "red" else "ok"
    if color == "red":
        return "clear"
    return "ok"


# ---------------------------------------------------------------- clearing wave


def slowest_cavalry(tribe, troops: dict) -> str | None:
    table = UNIT_FIELDS_PER_HOUR.get(tribe) or {}
    clear = CLEAR_UNIT.get(tribe)
    cavalry = [
        unit
        for unit in CAVALRY.get(tribe, ())
        if int((troops or {}).get(unit) or 0) > 0 and unit in table
    ]
    if not cavalry:
        return None
    # On a tie the clearing unit wins, so no extra trooper is needed.
    return min(cavalry, key=lambda unit: (table[unit], unit != clear))


def rainbow_units(tribe, rows: list) -> list[str]:
    """Cavalry types the open rainbow rows of this village use."""
    found = []
    for slot in rows:
        for unit in CAVALRY.get(tribe, ()):
            if int((slot.get("troops") or {}).get(unit) or 0) > 0 and unit not in found:
                found.append(unit)
    return found


def clear_wave(
    tribe,
    row_troops: dict,
    home: dict,
    rainbow: list[str],
    pending_need: dict | None = None,
    count: int = CLEAR_COUNT,
) -> dict:
    """What to send to clear one row, or why not.

    Returns {"units": {...}, "reserve": n, "slowest": unit} or {"skip": reason, ...}.
    The clearing cavalry left at home after the wave must be at least the smallest
    home count among the other cavalry the rainbow uses, and home must still hold
    the follow-up wave for this row plus rows already queued this round.
    """
    unit = CLEAR_UNIT.get(tribe)
    if not unit:
        return {"skip": "tribe_off"}
    home = {key: int(value or 0) for key, value in (home or {}).items()}
    units = {unit: int(count)}
    slowest = slowest_cavalry(tribe, row_troops)
    if slowest and slowest != unit:
        units[slowest] = 1
    if slowest and slowest != unit and home.get(slowest, 0) < 1:
        return {"skip": "missing_slowest", "slowest": slowest}
    if home.get(unit, 0) < units[unit]:
        return {"skip": "short_clear", "have": home.get(unit, 0), "unit": unit}
    after = dict(home)
    for key, value in units.items():
        after[key] = after.get(key, 0) - value
    others = [key for key in rainbow if key != unit]
    reserve = min((after.get(key, 0) for key in others), default=0)
    if after.get(unit, 0) < reserve:
        return {
            "skip": "reserve",
            "unit": unit,
            "left": after.get(unit, 0),
            "reserve": reserve,
        }
    need = dict(pending_need or {})
    for key, value in (row_troops or {}).items():
        need[key] = need.get(key, 0) + int(value or 0)
    short = sorted(key for key, value in need.items() if value > 0 and after.get(key, 0) < value)
    if short:
        return {"skip": "follow_short", "short": short}
    return {"units": units, "reserve": reserve, "slowest": slowest}


# ---------------------------------------------------------------- troop plan


def slowest_speed(tribe, troops: dict) -> float | None:
    table = UNIT_FIELDS_PER_HOUR.get(tribe) or {}
    speeds = [table[unit] for unit, value in (troops or {}).items() if int(value or 0) > 0 and unit in table]
    return float(min(speeds)) if speeds else None


def round_trip_seconds(distance, tribe, troops: dict, world_speed: float = 1.0) -> float | None:
    """Out and back at the slowest troop of the row: 2 × distance ÷ speed × 3600 ÷ world speed."""
    speed = slowest_speed(tribe, troops)
    try:
        fields = float(distance)
    except (TypeError, ValueError):
        return None
    if not speed or fields <= 0:
        return None
    return 2 * fields / speed * 3600 / float(world_speed or 1)


def row_plan_need(slot: dict, tribe, gap: float = PLAN_GAP_SECONDS, world_speed: float = 1.0) -> dict | None:
    """Troops this row ties up to be sent every gap seconds.

    waves = floor(round trip ÷ gap) + 1. The row needs troops × waves; floor(...)
    of those waves are on the road at any time, one more must be home at the click.
    """
    troops = {key: int(value or 0) for key, value in (slot.get("troops") or {}).items() if int(value or 0) > 0}
    trip = round_trip_seconds(slot.get("distance"), tribe, troops, world_speed)
    if not troops or trip is None:
        return None
    waves = math.floor(trip / gap) + 1
    return {
        "waves": waves,
        "out": waves - 1,
        "trip": trip,
        "need": {key: value * waves for key, value in troops.items()},
        "per_wave": troops,
    }


def plan_village(
    rows: list,
    tribe,
    home: dict,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    open_limit: int = OPEN_PER_ROUND,
) -> dict:
    """Which oasis rows of one village fit the troops.

    rows: open rows and candidate rows in list order, then row order. Owned troops
    are estimated as home + the waves of every open row that are on the road.
    Rows are added in order until one does not fit; that row and every row after it
    are over the limit. Candidate rows need a 5% margin so a row is not opened and
    closed again on small changes.
    """
    plans = []
    for slot in rows:
        plan = row_plan_need(slot, tribe, gap, world_speed)
        if plan is None:
            return {"unread": row_key(slot), "close": [], "open": [], "keep": [], "total": {}}
        plans.append((slot, plan))
    total = {key: int(value or 0) for key, value in (home or {}).items()}
    for slot, plan in plans:
        if slot.get("active"):
            for key, value in plan["per_wave"].items():
                total[key] = total.get(key, 0) + value * plan["out"]
    used: dict[str, int] = {}
    keep, close, opened = [], [], []

    def add(base: dict, plan: dict) -> dict:
        trial = dict(base)
        for key, value in plan["need"].items():
            trial[key] = trial.get(key, 0) + value
        return trial

    # Open rows first, in order. The first that does not fit and every open row after it close.
    over = False
    for slot, plan in plans:
        if not slot.get("active"):
            continue
        trial = add(used, plan)
        if not over and all(value <= total.get(key, 0) for key, value in trial.items()):
            used = trial
            keep.append(slot)
        else:
            over = True
            close.append(slot)
    # Then off rows, in order, with a margin, a few per round. Stop at the first that does not fit.
    if not close:
        for slot, plan in plans:
            if slot.get("active") or len(opened) >= open_limit:
                continue
            trial = add(used, plan)
            if not all(value <= total.get(key, 0) * (1.0 - REOPEN_HEADROOM) for key, value in trial.items()):
                break
            used = trial
            opened.append(slot)
            keep.append(slot)
    keep.sort(key=lambda slot: rows.index(slot))
    last = keep[-1] if keep else None
    return {
        "unread": None,
        "keep": keep,
        "close": close,
        "open": opened,
        "total": total,
        "used": used,
        "last": None if last is None else {"list_id": last["list_id"], "order": last.get("order")},
    }


# ---------------------------------------------------------------- 11 minutes


def overdue_rows(rows: list, state: dict, now: float) -> list[tuple[dict, float]]:
    """Open oasis rows not sent for more than 11 minutes, with their age in seconds."""
    late = []
    for slot in rows:
        if not slot.get("active"):
            continue
        sent = state["row_sent"].get(row_key(slot))
        if sent is None:
            continue
        age = now - float(sent)
        if age > ROW_LIMIT_SECONDS:
            late.append((slot, age))
    return late


def record_row_sends(state: dict, list_id, arrivals: list, sent_at: float, rows: list) -> list[dict]:
    """Stamp each row the farm-list send launched. Returns rows the game refused."""
    by_slot = {str(slot.get("slot_id")): slot for slot in rows if slot.get("slot_id") is not None}
    by_xy = {(int(slot["x"]), int(slot["y"])): slot for slot in rows}
    refused = []
    for item in arrivals or []:
        slot = by_slot.get(str(item.get("slot_id"))) if item.get("slot_id") else None
        if slot is None and item.get("x") is not None and item.get("y") is not None:
            slot = by_xy.get((int(item["x"]), int(item["y"])))
        if slot is None:
            continue
        if item.get("failed"):
            refused.append({"slot": slot, "error": item.get("error") or "refused"})
            continue
        state["row_sent"][row_key(slot)] = sent_at
    return refused


def start_grace(state: dict, slot: dict, sent_at: float, arrive: float | None, tribe=None) -> None:
    if arrive is None:
        speed = slowest_speed(tribe, slot.get("troops") or {})
        try:
            arrive = sent_at + float(slot.get("distance")) / speed * 3600 if speed else None
        except (TypeError, ValueError):
            arrive = None
    state["grace"][row_key(slot)] = {"sent_at": sent_at, "arrive": arrive or sent_at}


# ---------------------------------------------------------------- alerts


ALERT_TITLES = {
    "sword": "非綠洲羊單黃/紅劍，已關掉該列",
    "oasis_red": "綠洲列清兵後仍紅劍，已關掉該列",
    "oasis_yellow": "綠洲列黃劍（有死兵）",
    "ownership": "所有權變更被遊戲停用（未動）",
    "overdue": "綠洲列超過 11 分鐘未發",
    "skipped": "羊單或列被跳過",
    "row_failed": "羊單送出時有列沒發出",
    "clear_blocked": "清兵波未派",
    "close_failed": "關列失敗",
    "plan": "兵力規劃調整",
    "unknown_list": "無法判斷羊單類型",
    "plan_unread": "兵力規劃無法計算",
    "error": "執行錯誤",
}
ALERT_ORDER = list(ALERT_TITLES)
MAX_LINES_PER_KIND = 12


class Alerts:
    """Collect alerts for one round. Each key is sent once, or once per cooldown."""

    def __init__(self, state: dict, now: float | None = None):
        self.state = state
        self.now = time.time() if now is None else now
        self.items: dict[str, list[str]] = {}

    def once(self, kind: str, key: str, text: str) -> bool:
        """Send once for this key, e.g. one report or one ownership change."""
        mark = f"{kind}:{key}"
        if mark in self.state["notified"]:
            return False
        self.state["notified"][mark] = self.now
        self.items.setdefault(kind, []).append(text)
        return True

    def every(self, kind: str, key: str, text: str, cooldown: float | None = None) -> bool:
        """Send now, then not again for this key until the cooldown ends."""
        wait = COOLDOWN_SECONDS.get(kind, 30 * 60) if cooldown is None else cooldown
        mark = f"{kind}:{key}"
        last = self.state["alerted"].get(mark)
        if last is not None and self.now - float(last) < wait:
            return False
        self.state["alerted"][mark] = self.now
        self.items.setdefault(kind, []).append(text)
        return True

    def always(self, kind: str, text: str) -> None:
        self.items.setdefault(kind, []).append(text)

    def render(self) -> str:
        blocks = list(self.state.get("pending_alerts") or [])
        self.state["pending_alerts"] = []
        for kind in ALERT_ORDER:
            lines = self.items.get(kind) or []
            if not lines:
                continue
            shown = lines[:MAX_LINES_PER_KIND]
            block = [f"【{ALERT_TITLES[kind]}】"] + [f"- {line}" for line in shown]
            if len(lines) > len(shown):
                block.append(f"- …另 {len(lines) - len(shown)} 筆")
            blocks.append("\n".join(block))
        self.items = {}
        return "\n\n".join(blocks)[:3900]

    def stash(self) -> None:
        """Keep this round's text for the next round when the round fails midway."""
        text = self.render()
        if text:
            self.state["pending_alerts"] = [text]
