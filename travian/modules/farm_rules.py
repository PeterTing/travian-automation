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
import random
import re
import time

from travian.modules.patrol import UNIT_FIELDS_PER_HOUR, sword_color, target_key

ROW_LIMIT_SECONDS = 11 * 60
# Each row is sent at a random moment 10:00-10:40 after its last send. A row that
# reaches 10:50 goes first. 11:00 is the wall; past it the row is reported.
SEND_EARLIEST_SECONDS = 10 * 60
SEND_TARGET_LATEST_SECONDS = 10 * 60 + 40
SEND_HARD_SECONDS = 10 * 60 + 50
# Actual send cadence is randomized in [600, 640]s (live median ~610s, mean ~612s).
# Using 610s avoids cliff-edge +1 wave overcounts on ~100 min outer oases while staying below the mean.
PLAN_GAP_SECONDS = SEND_EARLIEST_SECONDS + 16
GRACE_SLACK_SECONDS = 90
# Only reports within this window after expected follow-up arrival count as the follow-up wave.
GRACE_LANDING_WINDOW = 15 * 60
# The follow-up wave must land at least this long after the clearing wave.
FOLLOW_MARGIN_SECONDS = 30
FOLLOW_CHECK_RETRY_SECONDS = 120
GRACE_MAX_SECONDS = 3 * 3600
REOPEN_HEADROOM = 0.005
PLAN_INTERVAL_SECONDS = 20 * 60
NOTE_KEEP_SECONDS = 7 * 24 * 3600
ROW_SENDS_KEEP_SECONDS = 6 * 3600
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

# Clearing cavalry per tribe. Egyptians clear with Resheph Chariot (t6, attack 110);
# without a clearing unit their closed oasis rows could never be cleared and reopened
# (live 00-1C: all 11 oasis rows off, plan wanted to open 3 but every clear was tribe_off).
# Spartans do not clear.
CLEAR_UNIT = {
    6: "t6",  # Egyptian Resheph Chariot
    3: "t4",  # Gaul Theutates Thunder
    7: "t4",  # Hun Steppe Rider
    1: "t5",  # Roman Equites Imperatoris
    2: "t1",  # Teuton Clubswinger (infantry, slower than the cavalry)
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


def slot_color(slot: dict) -> str | None:
    """Sword colour of a row's last raid.

    The drawn row's class (attack_won_withoutLosses_small, attack_won_withLosses_small,
    attack_lost_small) wins. Page data (lastRaid.icon 1/2/3) is the fallback for rows
    that are not drawn.
    """
    drawn = sword_color(slot.get("raid_class"))
    return drawn if drawn else sword_color(slot.get("icon"))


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
    known_dicts = (
        "row_sent", "row_target", "grace", "closed", "ownership", "notified", "alerted", "planned_at", "speed",
        "smithy", "follow_after", "refused_rows", "close_retry", "reopen_after", "plan_total", "open_pending",
        "allow_yellow", "reopened_red", "clearing_waves", "clear_meta", "clear_unconfirmed", "row_sends", "row_opened_at",
        "fragile_checked_at", "meta",
    )
    for name in known_dicts:
        value = raw.get(name)
        state[name] = dict(value) if isinstance(value, dict) else {}
    pending = raw.get("pending_alerts")
    state["pending_alerts"] = list(pending) if isinstance(pending, list) else []
    # Preserve any additional planner state keys so they are never silently dropped on reload/save.
    for key, value in raw.items():
        if key in state or key == "start_all_holds":
            continue
        if isinstance(value, dict):
            state[key] = dict(value)
        elif isinstance(value, list):
            state[key] = list(value)
        else:
            state[key] = value
    return state


def prune_rules(state: dict, now: float) -> None:
    for name in ("notified", "alerted"):
        state[name] = {
            key: stamp
            for key, stamp in state[name].items()
            if now - float(stamp or 0) < NOTE_KEEP_SECONDS
        }
    def _grace_alive(grace: object) -> bool:
        if not isinstance(grace, dict):
            return False
        if grace.get("pending"):
            return now - float(grace.get("sent_at") or 0) <= GRACE_MAX_SECONDS
        arrive = unix_time(grace.get("arrive"))
        if arrive is None:
            arrive = float(grace.get("sent_at") or 0)
        return now <= arrive + GRACE_MAX_SECONDS

    state["grace"] = {
        key: grace
        for key, grace in state["grace"].items()
        if _grace_alive(grace)
    }
    state["clearing_waves"] = {
        key: wave
        for key, wave in (state.get("clearing_waves") or {}).items()
        if isinstance(wave, dict) and float(wave.get("return_at") or 0) > now
    }
    state["clear_meta"] = {
        key: meta
        for key, meta in (state.get("clear_meta") or {}).items()
        if isinstance(meta, dict) and key in state["grace"]
    }
    pruned_sends: dict[str, list[float]] = {}
    for key, stamps in (state.get("row_sends") or {}).items():
        if not isinstance(stamps, list):
            continue
        kept = [float(ts) for ts in stamps if now - float(ts or 0) < ROW_SENDS_KEEP_SECONDS]
        if kept:
            pruned_sends[key] = kept
    state["row_sends"] = pruned_sends
    state["row_opened_at"] = {
        key: float(stamp)
        for key, stamp in (state.get("row_opened_at") or {}).items()
        if now - float(stamp or 0) < ROW_SENDS_KEEP_SECONDS
    }


# ---------------------------------------------------------------- oasis test


def is_oasis_row(slot: dict) -> tuple[bool, str]:
    """Is this row's target an oasis, and why.

    Page data on this server leaves the target name empty for oases while villages
    carry a village or player name. A flag or type that says oasis wins first.
    """
    if slot.get("is_oasis") is True:
        return True, "flag"
    _tt = str(slot.get("target_type") or "").strip().lower()
    if "oasis" in _tt or _tt == "3":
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


# Canonical parked/holding/standby list classifier — strictly by list purpose (name/role),
# NEVER by active == 0.
STANDBY_LIST_EXACT_LOWER = frozenset({
    "觀察",
    "山洞大於倉庫",
    "auto-dead-pending",
    "auto-dead-failed",
})
MANUAL_HOLDING_LIST_EXACT_LOWER = frozenset({
    "next target",
    "wait-scout",
    "wait scout",
    "scout",
})
HOLDING_LIST_EXACT_LOWER = STANDBY_LIST_EXACT_LOWER | MANUAL_HOLDING_LIST_EXACT_LOWER
HOLDING_AUTO_DEAD_MARKERS = ("waiting", "standby", "parked")
OASIS_LIST_NAME_TOKENS = (
    "oasis",
    "綠洲",
    "绿洲",
    "wood-crop",
    "iron-brick",
    "brick-iron",
    "brick-icon",
)


def is_standby_farm_list(name) -> bool:
    """True iff list name is a system standby/observation/cranny list (never derived from active==0)."""
    raw = str(name or "").strip()
    if not raw:
        return False
    low = raw.lower()
    if low in STANDBY_LIST_EXACT_LOWER or raw in STANDBY_LIST_EXACT_LOWER:
        return True
    return low.startswith("auto-dead-") and any(m in low for m in HOLDING_AUTO_DEAD_MARKERS)


def is_holding_list_name(name) -> bool:
    """True iff list name denotes any parked/holding/standby list (never derived from active==0)."""
    if is_standby_farm_list(name):
        return True
    raw = str(name or "").strip()
    return bool(raw) and raw.lower() in MANUAL_HOLDING_LIST_EXACT_LOWER


def is_oasis_list(farm_list: dict | None, rows: list | None = None) -> bool:
    """True iff a farm list is an oasis list by rows or name (never holding or auto-dead-*)."""
    name = str((farm_list or {}).get("name") or "").strip()
    if is_holding_list_name(name):
        return False
    low = name.lower()
    if low.startswith("auto-dead-"):
        return False
    if rows:
        kind, _ = classify_list(rows)
        if kind == "oasis":
            return True
    return any(tok in low for tok in OASIS_LIST_NAME_TOKENS)


def classify_list_purpose(
    farm_list: dict | None,
    rows: list | None = None,
    *,
    disabled_village_ids: set[int] | frozenset[int] | None = None,
) -> str:
    """Unified list purpose classifier: disabled_village | holding | oasis | farm | empty.

    Never derives parked/holding status from active == 0.
    """
    fl = farm_list or {}
    vid = fl.get("village_id")
    if vid is None and isinstance(fl.get("ownerVillage"), dict):
        vid = fl["ownerVillage"].get("id")
    if vid is not None and disabled_village_ids:
        try:
            if int(vid) in disabled_village_ids:
                return "disabled_village"
        except (TypeError, ValueError):
            pass
    if is_holding_list_name(fl.get("name")):
        return "holding"
    if is_oasis_list(fl, rows):
        return "oasis"
    if rows:
        return "farm"
    return "empty"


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


def _same_report(a, b) -> bool:
    """Same last-raid report. Unknown times count as the same (old) report."""
    ta, tb = _stamp_text(a), _stamp_text(b)
    if not ta or not tb:
        return True
    if ta == tb:
        return True
    ua, ub = unix_time(a), unix_time(b)
    if ua is None or ub is None:
        # One side is a clock time (HH:MM:SS) and the other unix: cannot compare, treat as old.
        return True
    return ua == ub


def note_manual_reopens(rows: list, state: dict, now: float) -> list[str]:
    """Non-oasis rows the bot closed for a sword and that are on again: someone reopened them.

    They leave "closed". A yellow-sword close (or an old record without a colour that
    shows yellow now) goes to allow_yellow: yellow swords no longer close it.
    A red-sword close goes to reopened_red: the same old red report does not close it again.
    """
    noted = []
    closed = state.setdefault("closed", {})
    for slot in rows:
        key = row_key(slot)
        record = closed.get(key)
        if not isinstance(record, dict) or record.get("reason") != "sword":
            continue
        if not slot.get("active"):
            # Seen off after the bot closed it: a later "on" is a manual reopen.
            record["seen_off"] = True
            continue
        if "color" in record and not record.get("seen_off"):
            # Closed this round (or the page has not shown it off yet): not a reopen.
            continue
        closed.pop(key, None)
        colour = record.get("color")
        current = slot_color(slot)
        # Prefer the report currently displayed on the reopened slot so an older close record
        # (superseded by an in-flight raid while the row was off) never triggers an immediate
        # re-close on the very same report the user or bot just reopened over.
        slot_raid = slot.get("raid_at")
        raid_at = slot_raid if _stamp_text(slot_raid) else record.get("raid_at")
        if colour == "yellow" or (not colour and current == "yellow") or (colour != "red" and current == "yellow"):
            state.setdefault("allow_yellow", {})[key] = {"at": now, "raid_at": raid_at}
            state.setdefault("reopened_red", {}).pop(key, None)
        else:
            state.setdefault("reopened_red", {})[key] = {"at": now, "raid_at": raid_at}
        noted.append(key)
    return noted


def record_bot_sword_reopens(state: dict, rows: list, now: float) -> list[str]:
    """Record bot-initiated cleared-sword reopens so farm_list waits for a new report.

    Unlike note_manual_reopens, this does not require a prior closed[key] record with
    seen_off=True; the caller explicitly confirms each slot was activated after being
    verified defender-free / cleared.
    """
    noted = []
    closed = state.setdefault("closed", {})
    for slot in rows:
        if slot.get("list_id") is None or slot.get("x") is None or slot.get("y") is None:
            continue
        key = row_key(slot)
        prior = closed.pop(key, None)
        colour = slot_color(slot)
        if not colour and isinstance(prior, dict):
            colour = str(prior.get("color") or "")
        slot_raid = slot.get("raid_at")
        raid_at = slot_raid if _stamp_text(slot_raid) else (prior.get("raid_at") if isinstance(prior, dict) else None)
        if colour == "yellow":
            state.setdefault("allow_yellow", {})[key] = {"at": now, "raid_at": raid_at}
            state.setdefault("reopened_red", {}).pop(key, None)
        else:
            state.setdefault("reopened_red", {})[key] = {"at": now, "raid_at": raid_at}
        noted.append(key)
    return noted


def farm_row_action(slot: dict, state: dict) -> str:
    """Non-oasis row: "ownership", "skip", "close", or "ok"."""
    key = row_key(slot)
    if key in state["ownership"]:
        return "ownership"
    if not slot.get("active"):
        return "skip"
    colour = slot_color(slot)
    allowed = (state.get("allow_yellow") or {}).get(key)
    if allowed is not None:
        # Reopened by hand after a yellow sword: yellow never closes it again.
        if colour == "red" and not _same_report(slot.get("raid_at"), allowed.get("raid_at")):
            return "close"
        return "ok"
    held = (state.get("reopened_red") or {}).get(key)
    if held is not None and colour in {"yellow", "red"} and _same_report(slot.get("raid_at"), held.get("raid_at")):
        # Reopened by hand after a red sword: wait for a new report before judging.
        return "ok"
    if colour in {"yellow", "red"}:
        return "close"
    return "ok"


def grace_status(slot: dict, grace: dict | None, now: float) -> str:
    """"none", "waiting" (old swords are ignored), or "landed" (a new report exists)."""
    if not grace:
        return "none"
    report_at = unix_time(slot.get("raid_at"))
    sent_at = float(grace.get("sent_at") or 0)
    arrive = unix_time(grace.get("arrive"))
    if arrive is None:
        arrive = sent_at
    if (
        report_at is not None
        and slot_color(slot) in ("red", "yellow")
        and report_at > sent_at + GRACE_SLACK_SECONDS
        and (grace.get("pending") or report_at < arrive - GRACE_SLACK_SECONDS)
    ):
        # A red/yellow report landed well after clearing/reopening departed (e.g. an
        # earlier in-flight wave hitting respawned animals like 159|140 at 17:22:42).
        # Stop ignoring it so the send lane closes the row immediately and the check
        # lane can re-clear instead of waiting up to hours for follow-up arrival.
        return "none"
    if grace.get("pending"):
        # Opened, but its own send has not gone out yet.
        return "waiting" if now - sent_at <= GRACE_MAX_SECONDS else "none"
    if now > arrive + GRACE_MAX_SECONDS:
        return "none"
    if report_at is not None and report_at >= arrive - GRACE_SLACK_SECONDS:
        if report_at > arrive + GRACE_LANDING_WINDOW:
            return "none"
        return "landed"
    return "waiting"


def oasis_row_action(slot: dict, state: dict, now: float) -> str:
    """Oasis row decision.

    "ownership"   left alone, reported once
    "closed"      switched off earlier by a red sword after a clear; Peter decides
    "grace"       just reopened; old swords are ignored until the follow-up lands
    "close_red"   the follow-up wave also came back red/yellow: switch off and report
    "clear"       red/yellow sword on an open row: clear, then send
    "candidate"   off row inside a list in use: may be cleared and reopened
    "ok"          keep sending
    """
    key = row_key(slot)
    if key in state["ownership"]:
        return "ownership"
    color = slot_color(slot)
    if not slot.get("active"):
        closed = state["closed"].get(key) or {}
        if closed.get("reason") == "sword":
            # Peter 2026-12-23: a sword close is not permanent. Once a later report is
            # green again the row returns to the normal oasis logic and the troop plan
            # may reopen it from the front.
            # A closed row never raids, so its report never changes: treating a still red/yellow
            # sword close as permanently "closed" left it stuck forever (live 180|147, 63|47, 73|41).
            # It is a candidate again; the troop plan clears it with a clearing wave before reopening
            # from the front, like any other inactive oasis row.
            return "candidate"
        return "candidate"
    status = grace_status(slot, state["grace"].get(key), now)
    if status == "waiting":
        return "grace"
    if status == "landed":
        return "close_red" if color in ("red", "yellow") else "ok"
    if color in ("red", "yellow"):
        return "clear"
    return "ok"


# ---------------------------------------------------------------- clearing wave


def slowest_cavalry(tribe, troops: dict) -> str | None:
    table = UNIT_FIELDS_PER_HOUR.get(tribe) or {}
    clear = CLEAR_UNIT.get(tribe)
    # The clearing unit counts too when the row uses it (Teuton Clubswinger is part of the
    # Teuton rainbow and is its slowest unit), so no faster trooper is added on top.
    pool = list(CAVALRY.get(tribe, ()))
    if clear and clear not in pool:
        pool.append(clear)
    cavalry = [
        unit
        for unit in pool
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


CLEAR_DEMAND_BUFFER = 1.10
CLEAR_STEADY_MARGIN = 0.0
CLEAR_SEND_ROUND_SECONDS = 600.0
REOPEN_RETRY_SECONDS = 5 * 60


def steady_troop_need(
    items: list[tuple[dict, dict]],
    *,
    gap: float = PLAN_GAP_SECONDS,
) -> dict[str, int]:
    """Aggregate steady-state troops needed for a set of (slot, row_plan_need) pairs.

    For each unit, caps the naive per-row discrete sum sum(floor(trip/gap) + 1) by the
    continuous Little's Law demand plus one full wave of the largest single farm list:
      min(discrete_sum, ceil(sum(per_wave * trip / gap)) + max_list_wave)
    This preserves exact worst-case coverage for single lists and simultaneous bursts while
    eliminating ~0.5 wave/row cross-list rounding waste on multi-list villages.
    """
    discrete: dict[str, int] = {}
    exact: dict[str, float] = {}
    by_list: dict[object, dict[str, int]] = {}
    for slot, plan in items:
        lid = slot.get("list_id")
        list_bag = by_list.setdefault(lid, {})
        trip_waves = float(plan["trip"]) / float(gap)
        for key, value in plan["need"].items():
            discrete[key] = discrete.get(key, 0) + int(value)
        for key, value in plan["per_wave"].items():
            v = int(value)
            exact[key] = exact.get(key, 0.0) + v * trip_waves
            list_bag[key] = list_bag.get(key, 0) + v
    out: dict[str, int] = {}
    for key, disc in discrete.items():
        max_list = max((bag.get(key, 0) for bag in by_list.values()), default=0)
        # Rows are sent staggered across [600, 640]s rather than as one 100-row simultaneous burst.
        burst = min(max_list, max(6, math.ceil(max_list * 0.05)))
        cont = math.ceil(exact.get(key, 0.0)) + burst
        out[key] = min(disc, cont)
    return out


def clear_demand(
    tribe,
    oasis_rows: list,
    farm_rows: list,
    clear_round_trip: float | None,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level=0,
) -> dict:
    """What the open rows of one village need, for the clearing-wave reserve.

    steady: troops tied up to keep every open row (and rows reopened this round) sending.
    window: troops the open rows send while the clearing wave is away, at least one full send round.
    burst: one send of every open row. In steady state the waves sent a round trip ago come back
    at the same rate as new sends leave, so while the clearing wave is away home only has to cover
    the next send of each open row, not every send until the clearing wave returns.
    """
    steady: dict[str, int] = {}
    window: dict[str, int] = {}
    burst: dict[str, int] = {}
    span = max(float(clear_round_trip or 0.0), CLEAR_SEND_ROUND_SECONDS)

    def add(target: dict, troops: dict, times: int) -> None:
        for key, value in (troops or {}).items():
            value = int(value or 0)
            if value > 0:
                target[key] = target.get(key, 0) + value * times

    planned_oasis: list[tuple[dict, dict]] = []
    oasis_by_list: dict[object, dict[str, int]] = {}
    oasis_total_wave: dict[str, int] = {}
    for slot in oasis_rows:
        plan = row_plan_need(slot, tribe, gap, world_speed, artifact, ts_level)
        troops = {key: int(value or 0) for key, value in (slot.get("troops") or {}).items()}
        if plan is not None:
            planned_oasis.append((slot, plan))
            sends = max(1, min(math.ceil(span / CLEAR_SEND_ROUND_SECONDS), math.ceil(plan["trip"] / CLEAR_SEND_ROUND_SECONDS)))
        else:
            add(steady, troops, 1)
            sends = max(1, math.ceil(span / CLEAR_SEND_ROUND_SECONDS))
        add(window, troops, sends)
        add(oasis_total_wave, troops, 1)
        add(oasis_by_list.setdefault(slot.get("list_id"), {}), troops, 1)
    if planned_oasis:
        add(steady, steady_troop_need(planned_oasis, gap=gap), 1)
    if oasis_total_wave:
        for key, total_w in oasis_total_wave.items():
            max_l = max((bag.get(key, 0) for bag in oasis_by_list.values()), default=0)
            # The open oasis rows of a village send together as one batch (live 07-1C
            # oasis-wood-crop: 86 rows at 19:38:14), so the next send needs every open row's
            # troops, not a 65% share. With 65% the 19:42 clearing wave left only ~102 t4 home
            # against a reserve of 68, and the oasis batch went partial and late.
            burst[key] = total_w
    for slot in farm_rows:
        troops = {key: int(value or 0) for key, value in (slot.get("troops") or {}).items()}
        trip = round_trip_seconds(slot.get("distance"), tribe, troops, world_speed, artifact, ts_level)
        add(steady, troops, 1)
        sends = 1 if trip is None else max(1, math.ceil(span / CLEAR_SEND_ROUND_SECONDS))
        add(window, troops, sends)
        if not oasis_total_wave:
            add(burst, troops, 1)
    return {"steady": steady, "window": window, "burst": burst}


def dead_farm_surplus_budget(
    home: dict,
    oasis_rows: list,
    *,
    tribe=None,
    total_owned: dict | None = None,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level: int = 0,
    open_pending: int = 0,
    reserve_steady: bool = True,
) -> dict[str, int]:
    """Single source of truth for per-village, per-unit troop surplus available to dead farms.

    Every village/unit reserves full oasis capacity first (across all configured oasis rows,
    active or temporarily closed), and only the remaining surplus is available to dead-farm
    planning and sending:
    - If oasis_rows is non-empty and NO oasis row is currently active (recovering after a
      shortage), every unit used by oasis_rows has 0 dead-farm surplus.
    - Otherwise, caps each unit by BOTH:
        1. home[u] - ceil(active_oasis_burst[u] * CLEAR_DEMAND_BUFFER)
        2. total_owned[u] - ceil(all_oasis_steady[u] * CLEAR_DEMAND_BUFFER)  (when total_owned is given)
    - While open_pending > 0 (farm plan is actively clearing & reopening oasis rows), the
      village's clearing unit is reserved (0 dead-farm surplus) so clearing waves are never starved.
    - reserve_steady=False keeps only the home-minus-oasis-burst reserve. Ordinary manual
      lists (live 09-3C fat: one row of t4/t5/t6 = 5 each) use this: when the village's
      total owned t5/t6 is below the oasis steady demand, the steady cap is 0 forever and
      the list never sends even though thousands of those troops are home above the burst.
    """
    if not home:
        return {}
    out = {str(u): max(0, int(c or 0)) for u, c in home.items()}
    if not oasis_rows:
        return out
    active_oasis = [r for r in oasis_rows if r.get("active")]
    if not active_oasis:
        # Only reserve troops when the farm plan is actively recovering/reopening closed
        # oasis rows (open_pending > 0). Intentionally parked/idle 0-active oasis lists
        # (e.g., v=11607 oasis 0/14 with open_pending=0) must NOT block non-oasis sends.
        if int(open_pending or 0) > 0:
            for r in oasis_rows:
                for u, c in (r.get("troops") or {}).items():
                    if int(c or 0) > 0:
                        out[str(u)] = 0
        return out
    active_dem = clear_demand(
        tribe, active_oasis, [], None,
        world_speed=world_speed, artifact=artifact, ts_level=ts_level,
    )
    burst = active_dem.get("burst") or {}
    all_steady: dict[str, int] = {}
    if total_owned and reserve_steady:
        steady_rows = oasis_rows if int(open_pending or 0) > 0 else active_oasis
        all_steady = clear_demand(
            tribe, steady_rows, [], None,
            world_speed=world_speed, artifact=artifact, ts_level=ts_level,
        ).get("steady") or {}
    for unit in set(out) | set(burst) | set(all_steady):
        home_reserve = math.ceil(int(burst.get(unit, 0) or 0) * CLEAR_DEMAND_BUFFER)
        avail = max(0, int(home.get(unit, 0) or 0) - home_reserve)
        if total_owned and int(all_steady.get(unit, 0) or 0) > 0:
            steady_reserve = math.ceil(int(all_steady.get(unit, 0) or 0) * CLEAR_DEMAND_BUFFER)
            total_avail = max(0, int(total_owned.get(unit, 0) or 0) - steady_reserve)
            avail = min(avail, total_avail)
        out[str(unit)] = avail
    if int(open_pending or 0) > 0:
        cu = CLEAR_UNIT.get(tribe)
        if cu:
            # Reserve one clearing wave (CLEAR_COUNT) on top of the full oasis burst reserve
            # instead of zeroing the entire unit, so villages with large idle surplus above
            # (oasis_burst + clear_wave) can still send ordinary/dead-farm waves safely.
            out[str(cu)] = max(0, int(out.get(str(cu), 0) or 0) - int(CLEAR_COUNT))
        elif tribe is None:
            for r in oasis_rows:
                for u, c in (r.get("troops") or {}).items():
                    if int(c or 0) > 0:
                        out[str(u)] = 0
    return out


def clear_wave(
    tribe,
    row_troops: dict,
    home: dict,
    rainbow: list[str],
    pending_need: dict | None = None,
    count: int = CLEAR_COUNT,
    demand: dict | None = None,
    *,
    include_slowest: bool = True,
) -> dict:
    """What to send to clear one row, or why not.

    Returns {"units": {...}, "reserve": n, "slowest": unit} or {"skip": reason, ...}.
    The reserve comes from the real farm demand, not from idle troops of other types:
    after the wave, home must still cover the next send of every open row
    (demand_reserve: one burst, because returning waves refill home at the send rate), and the village total minus the clearing waves out must cover the
    steady need of every open row (steady_cap). Home must also hold the follow-up wave
    for this row plus rows already queued this round.
    Without demand (unknown village), only the follow-up check applies.
    """
    unit = CLEAR_UNIT.get(tribe)
    if not unit:
        return {"skip": "tribe_off"}
    home = {key: int(value or 0) for key, value in (home or {}).items()}
    units = {unit: int(count)}
    slowest = slowest_cavalry(tribe, row_troops) if include_slowest else None
    if slowest and slowest != unit:
        units[slowest] = 1
    budget = (demand.get("oasis_budget") or demand.get("total")) if demand else None
    clearing_out = (demand.get("clearing_out") or {}) if demand else {}
    checked = [key for key in units]
    reserve = 0
    if budget:
        # Unified troop snapshot path: first confirm the village's snapshot budget actually owns
        # the clearing wave, then check reserve and steady capacity against budget minus committed,
        # never against instantaneous home troops while raids are in transit.
        if slowest and slowest != unit and int(budget.get(slowest, 0)) - int(clearing_out.get(slowest, 0)) < 1:
            return {"skip": "missing_slowest", "slowest": slowest}
        if int(budget.get(unit, 0)) - int(clearing_out.get(unit, 0)) < units[unit]:
            return {
                "skip": "short_clear",
                "have": max(0, int(budget.get(unit, 0)) - int(clearing_out.get(unit, 0))),
                "need": units[unit],
                "unit": unit,
            }
        if demand:
            burst = demand["burst"] if demand.get("burst") is not None else (demand.get("window") or {})
            pending = pending_need or {}
            needs = {}
            for key in checked:
                base = int(burst.get(key, 0)) + int(pending.get(key, 0)) + int((row_troops or {}).get(key, 0) or 0)
                needs[key] = math.ceil(base * CLEAR_DEMAND_BUFFER)
            reserve = needs.get(unit, 0)
            for key in checked:
                have = int(budget.get(key, 0)) - int(clearing_out.get(key, 0)) - units.get(key, 0)
                if have < needs[key]:
                    return {"skip": "demand_reserve", "unit": key, "left": have, "need": needs[key], "reserve": needs[key]}
            steady = demand.get("steady") or {}
            for key in checked:
                b_total = int(budget.get(key, 0))
                have = b_total - int(clearing_out.get(key, 0)) - units.get(key, 0)
                need = math.ceil(int(steady.get(key, 0)) * (1.0 + CLEAR_STEADY_MARGIN))
                if have < need:
                    # If theoretical steady demand already exceeds total owned troops (e.g. 09-3C:
                    # total=8806 < steady_need=10614 while 5202 sit idle at home), don't permanently
                    # deadlock clearing as long as physical home troops after this wave still cover
                    # at least two full Start-all oasis bursts plus the demand reserve.
                    home_after = int(home.get(key, 0)) - units.get(key, 0)
                    min_safe_home = max(int(needs.get(key, 0)), int(burst.get(key, 0)) * 2)
                    if not (need > b_total and home_after >= min_safe_home):
                        return {"skip": "steady_cap", "unit": key, "left": have, "need": need, "reserve": reserve}
        need_follow = dict(pending_need or {})
        for key, value in (row_troops or {}).items():
            need_follow[key] = need_follow.get(key, 0) + int(value or 0)
        short_follow = sorted(
            key for key, value in need_follow.items()
            if value > 0 and (int(budget.get(key, 0)) - int(clearing_out.get(key, 0)) - units.get(key, 0)) < value
        )
        if short_follow:
            return {"skip": "follow_short", "short": short_follow}
        # Snapshot confirms the village owns enough troops; check physical home count for dispatch.
        # If troops are temporarily in transit, defer ("in_transit") instead of reporting short_clear.
        if slowest and slowest != unit and home.get(slowest, 0) < 1:
            if int(budget.get(slowest, 0)) - int(clearing_out.get(slowest, 0)) >= 1:
                return {
                    "skip": "in_transit",
                    "unit": slowest,
                    "slowest": slowest,
                    "have": home.get(slowest, 0),
                    "need": 1,
                    "total": int(budget.get(slowest, 0)),
                    "reserve": reserve,
                }
            return {"skip": "missing_slowest", "slowest": slowest}
        if home.get(unit, 0) < units[unit]:
            if int(budget.get(unit, 0)) - int(clearing_out.get(unit, 0)) >= units[unit]:
                return {
                    "skip": "in_transit",
                    "unit": unit,
                    "have": home.get(unit, 0),
                    "need": units[unit],
                    "total": int(budget.get(unit, 0)),
                    "reserve": reserve,
                }
            return {"skip": "short_clear", "have": home.get(unit, 0), "need": units[unit], "unit": unit}
        return {"units": units, "reserve": reserve, "slowest": slowest}

    # Legacy fallback when no unified troop snapshot is supplied.
    if slowest and slowest != unit and home.get(slowest, 0) < 1:
        return {"skip": "missing_slowest", "slowest": slowest}
    if home.get(unit, 0) < units[unit]:
        return {"skip": "short_clear", "have": home.get(unit, 0), "need": units[unit], "unit": unit}
    after = dict(home)
    for key, value in units.items():
        after[key] = after.get(key, 0) - value
    burst_checked = [key for key in checked if key == unit]
    if demand:
        burst = demand["burst"] if demand.get("burst") is not None else (demand.get("window") or {})
        pending = pending_need or {}
        needs = {}
        for key in checked:
            base = int(burst.get(key, 0)) + int(pending.get(key, 0)) + int((row_troops or {}).get(key, 0) or 0)
            needs[key] = math.ceil(base * CLEAR_DEMAND_BUFFER)
        reserve = needs.get(unit, 0)
        short = [key for key in burst_checked if after.get(key, 0) < needs[key]]
        if short:
            key = short[0]
            return {"skip": "demand_reserve", "unit": key, "left": after.get(key, 0), "need": needs[key], "reserve": needs[key]}
        for key in checked:
            if key == unit or key not in needs:
                continue
            have = after.get(key, 0)
            if have < needs[key]:
                return {"skip": "demand_reserve", "unit": key, "left": have, "need": needs[key], "reserve": needs[key]}
    need = dict(pending_need or {})
    for key, value in (row_troops or {}).items():
        need[key] = need.get(key, 0) + int(value or 0)
    short = sorted(key for key, value in need.items() if value > 0 and after.get(key, 0) < value)
    if short:
        return {"skip": "follow_short", "short": short}
    return {"units": units, "reserve": reserve, "slowest": slowest}


def clear_wave_speed(tribe, units: dict) -> float | None:
    """Speed of a clearing wave: its slowest unit, the clearing unit included (infantry for Teutons)."""
    return slowest_speed(tribe, units)


def follow_delay_until(
    clear_depart: float,
    clear_leg: float | None,
    follow_leg: float | None,
    *,
    reused: bool = False,
) -> float | None:
    """When the follow-up wave of a cleared row may leave, or None when it may leave now.

    The clearing wave must land first. When reusing an earlier in-flight clearing wave
    (reused=True), always wait until that wave has landed (+ FOLLOW_MARGIN_SECONDS)
    rather than subtracting follow_leg or releasing early. Unknown travel times count
    as "not safe", so the follow-up waits until the clearing wave has landed.
    """
    if clear_leg is None:
        return None if follow_leg is None else float(clear_depart) + GRACE_MAX_SECONDS
    clear_arrive = float(clear_depart) + float(clear_leg)
    if reused:
        return clear_arrive + FOLLOW_MARGIN_SECONDS
    # Sent right after the clearing wave, the follow-up leaves later; only a faster follow-up can land first.
    if follow_leg is not None and float(follow_leg) >= float(clear_leg):
        return None
    return clear_arrive + FOLLOW_MARGIN_SECONDS


def clearing_wait_keys(
    rows_by_list: dict,
    lists: dict,
    state: dict,
    villages: dict,
    now: float,
    *,
    world_speed: float = 1.0,
) -> set[str]:
    """Active row keys whose send right now could land before an unlanded clearing wave.

    Defense-in-depth for the send lane: even if a row is active in the UI and missing
    from follow_after, never send a raid whose arrival is not safely after the row's
    in-flight clearing wave lands.
    """
    held: set[str] = set()
    if not isinstance(state, dict) or not (state.get("clearing_waves") or {}):
        return held
    for list_id, rows in (rows_by_list or {}).items():
        fl = (lists or {}).get(str(list_id)) or {}
        vkey = str(fl.get("village_id") or "")
        vinfo = (villages or {}).get(vkey) or {}
        tribe = vinfo.get("tribe") if vinfo.get("tribe") in UNIT_FIELDS_PER_HOUR else None
        factor, level = speed_inputs(state, vkey, now)
        for slot in rows or ():
            if not slot.get("active"):
                continue
            key = row_key(slot)
            wave = outbound_clearing_wave(state, key, now)
            if wave is None:
                continue
            wait_until = float(wave["lands_at"]) + FOLLOW_MARGIN_SECONDS
            if float(now) >= wait_until:
                continue
            follow_leg = one_way_seconds(
                slot.get("distance"),
                slowest_speed(tribe, slot.get("troops") or {}),
                world_speed,
                factor,
                level,
            )
            if follow_leg is None or float(now) + float(follow_leg) < wait_until:
                held.add(key)
    return held


def grace_wait_keys(
    rows_by_list: dict,
    state: dict,
    now: float,
) -> set[str]:
    """Active row keys whose post-clear follow-up wave is already in flight and unproven.

    Once follow_single (or the send lane) launches the first follow-up wave (pending=False),
    hold further routine sends until that report lands so the bot never stacks 3-4 waves onto
    an oasis whose clearing result has not yet been confirmed. Pending=True rows are NOT held
    so a failed follow_single can still be launched by the routine send lane.
    """
    held: set[str] = set()
    grace_map = (state.get("grace") or {}) if isinstance(state, dict) else {}
    if not grace_map:
        return held
    for rows in (rows_by_list or {}).values():
        for slot in rows or ():
            if not slot.get("active"):
                continue
            key = row_key(slot)
            grace = grace_map.get(key)
            if not isinstance(grace, dict) or grace.get("pending"):
                continue
            if grace_status(slot, grace, now) == "waiting":
                held.add(key)
    return held


def oasis_bad_sword_keys(
    rows_by_list: dict,
    lists: dict,
    state: dict,
    now: float,
) -> set[str]:
    """Active oasis row keys whose latest report is red/yellow and not awaiting a pending/in-flight follow-up."""
    held: set[str] = set()
    grace_map = (state.get("grace") or {}) if isinstance(state, dict) else {}
    for list_id, rows in (rows_by_list or {}).items():
        fl = (lists or {}).get(str(list_id)) or {}
        name = str(fl.get("name") or "")
        if classify_list(rows or ())[0] != "oasis" and "oasis" not in name.lower():
            continue
        for slot in rows or ():
            if not slot.get("active"):
                continue
            if slot_color(slot) not in ("red", "yellow"):
                continue
            key = row_key(slot)
            grace = grace_map.get(key)
            if isinstance(grace, dict) and grace_status(slot, grace, now) == "waiting":
                continue
            held.add(key)
    return held


def cranny_blocked_keys(
    rows_by_list: dict,
    lists: dict,
    blocked_coords: set[tuple[int, int]] | frozenset[tuple[int, int]],
) -> set[str]:
    """Active non-oasis row keys whose target is marked observation_cranny_gt_warehouse.

    Do not rely on blank-name oasis fallback here: a village row whose target_name failed
    to parse must still be blocked if its coordinates match dead_farm_targets.
    """
    held: set[str] = set()
    if not blocked_coords:
        return held
    for list_id, rows in (rows_by_list or {}).items():
        fl = (lists or {}).get(str(list_id)) or {}
        if "oasis" in str(fl.get("name") or "").lower():
            continue
        for slot in rows or ():
            if not slot.get("active"):
                continue
            if slot.get("is_oasis") is True or "oasis" in str(slot.get("target_type") or "").lower():
                continue
            tname = " ".join(
                str(slot.get(f) or "") for f in ("target_name", "village_name", "player_name")
            ).strip()
            if tname and OASIS_WORDS.search(tname):
                continue
            if slot.get("x") is None or slot.get("y") is None:
                continue
            if (int(slot["x"]), int(slot["y"])) in blocked_coords:
                held.add(row_key(slot))
    return held


def parse_disabled_villages(raw) -> set[str]:
    """Tokens of farm.disabled_villages: village ids or names (e.g. "00-1C" or "00")."""
    return {part.strip().casefold() for part in str(raw or "").replace("，", ",").split(",") if part.strip()}


def load_disabled_village_tokens() -> set[str]:
    try:
        from travian.modules.runtime_config import get_param
        from travian.store import load

        return parse_disabled_villages(get_param(load(), "farm.disabled_villages"))
    except Exception:
        return set()


def village_is_disabled(village_id, village_name, tokens: set[str]) -> bool:
    """Match by village id, full village name, or the name prefix before '-' ("00" -> "00-1C")."""
    if not tokens:
        return False
    vid = str(village_id if village_id is not None else "").strip().casefold()
    if vid and vid in tokens:
        return True
    name = str(village_name or "").strip().casefold()
    if not name:
        return False
    if name in tokens:
        return True
    prefix = name.split("-", 1)[0]
    return bool(prefix) and prefix in tokens


def disabled_farm_list_ids(lists, tokens: set[str] | None = None) -> set[str]:
    """Ids (as str) of every farm list owned by a village in farm.disabled_villages."""
    tokens = load_disabled_village_tokens() if tokens is None else tokens
    if not tokens:
        return set()
    items = lists.values() if isinstance(lists, dict) else (lists or [])
    out: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        if village_is_disabled(item.get("village_id"), item.get("village"), tokens):
            out.add(str(item["id"]))
    return out


def disabled_village_row_keys(rows_by_list: dict, disabled_lists: set[str]) -> set[str]:
    """Every row key (active or not) on lists of disabled villages."""
    if not disabled_lists:
        return set()
    return {
        row_key(slot)
        for list_id, rows in (rows_by_list or {}).items()
        if str(list_id) in disabled_lists
        for slot in rows or ()
        if slot.get("x") is not None and slot.get("y") is not None
    }


# ---------------------------------------------------------------- troop plan


def slowest_speed(tribe, troops: dict) -> float | None:
    table = UNIT_FIELDS_PER_HOUR.get(tribe) or {}
    speeds = [table[unit] for unit, value in (troops or {}).items() if int(value or 0) > 0 and unit in table]
    return float(min(speeds)) if speeds else None


# Faster-troops artefacts (Travian: Legends support, "Artefact Effects" and
# "Troops Speed Increase & Tournament Square"): small (village) 2x, large
# (account) 1.5x, unique (account) 2x, on the whole trip. A negative Fool
# artefact inverts the value, so 1/2 and 1/1.5 are possible too.
ARTIFACT_SPEED = {"small": 2.0, "large": 1.5, "unique": 2.0}
KNOWN_SPEED_FACTORS = (0.5, 1 / 1.5, 1.0, 1.5, 2.0)
SPEED_SNAP = 0.08
SPEED_MAX_AGE_SECONDS = 3 * 3600
TOURNAMENT_LEVEL_MAX_AGE_SECONDS = 6 * 3600
SMITHY_LEVEL_MAX_AGE_SECONDS = 6 * 3600
# Tournament Square: +20% speed per level, only for the part of the trip beyond 20 fields.
TOURNAMENT_FREE_FIELDS = 20
TOURNAMENT_STEP = 0.20
MIN_PROBE_SECONDS = 30


def tournament_bonus(level) -> float:
    try:
        value = int(level or 0)
    except (TypeError, ValueError):
        value = 0
    return 1.0 + TOURNAMENT_STEP * max(0, min(20, value))


def one_way_seconds(distance, speed, world_speed: float = 1.0, artifact: float = 1.0, ts_level=0) -> float | None:
    """Travel time for one leg.

    The first 20 fields at the unit speed; the rest also gets the Tournament Square
    bonus. The artefact factor multiplies the whole leg, and so does the world speed.
    """
    try:
        fields = float(distance)
        speed = float(speed)
    except (TypeError, ValueError):
        return None
    if speed <= 0 or fields <= 0:
        return None
    near = min(fields, TOURNAMENT_FREE_FIELDS)
    far = max(fields - TOURNAMENT_FREE_FIELDS, 0.0)
    hours = near / speed + far / (speed * tournament_bonus(ts_level))
    return hours * 3600 / float(world_speed or 1) / float(artifact or 1)


def snap_speed_factor(measured) -> float:
    """A measured speed factor, snapped to a known artefact value.

    Anything that does not match a known value within 8% counts as no speed-up
    (1.0), so a bad reading can only make the plan slower and safer. A clear
    slow-down is kept, because ignoring it would undercount the waves on the road.
    """
    try:
        value = float(measured)
    except (TypeError, ValueError):
        return 1.0
    if value <= 0:
        return 1.0
    best = min(KNOWN_SPEED_FACTORS, key=lambda known: abs(value / known - 1))
    if abs(value / best - 1) <= SPEED_SNAP:
        return best
    return 1.0 if value > 1 else value


def measured_speed_factor(distance, tribe, units: dict, world_speed: float, observed_seconds) -> float | None:
    """Speed factor from a real travel time read on the send-confirm page.

    Only trips within 20 fields count, so the Tournament Square plays no part and
    what is left is the artefact effect.
    """
    try:
        fields = float(distance)
        seen = float(observed_seconds)
    except (TypeError, ValueError):
        return None
    if fields <= 0 or fields > TOURNAMENT_FREE_FIELDS or seen < MIN_PROBE_SECONDS:
        return None
    base = one_way_seconds(fields, slowest_speed(tribe, units), world_speed)
    if not base:
        return None
    return base / seen


def speed_inputs(state: dict, village_key: str, now: float) -> tuple[float, int]:
    """(artefact factor, tournament level) for one village. Unknown or stale -> (1.0, 0)."""
    info = (state.get("speed") or {}).get(str(village_key)) or {}
    factor = 1.0
    if now - float(info.get("factor_at") or 0) <= SPEED_MAX_AGE_SECONDS:
        factor = snap_speed_factor(info.get("factor"))
    level = 0
    if now - float(info.get("ts_at") or 0) <= TOURNAMENT_LEVEL_MAX_AGE_SECONDS:
        try:
            level = max(0, min(20, int(info.get("ts") or 0)))
        except (TypeError, ValueError):
            level = 0
    return factor, level


def remember_speed(state: dict, village_key: str, now: float, *, factor=None, ts_level=None) -> None:
    info = state.setdefault("speed", {}).setdefault(str(village_key), {})
    if factor is not None:
        info["factor"] = float(factor)
        info["factor_at"] = now
    if ts_level is not None:
        info["ts"] = int(ts_level)
        info["ts_at"] = now


def smithy_inputs(state: dict, village_key: str, now: float) -> dict[str, int]:
    """Cached per-unit Smithy upgrade levels for one village. Unknown or stale -> {}."""
    info = (state.get("smithy") or {}).get(str(village_key)) or {}
    if now - float(info.get("at") or 0) > SMITHY_LEVEL_MAX_AGE_SECONDS:
        return {}
    levels = info.get("levels")
    if not isinstance(levels, dict):
        return {}
    out: dict[str, int] = {}
    for unit, lvl in levels.items():
        try:
            out[str(unit)] = max(0, min(20, int(lvl or 0)))
        except (TypeError, ValueError):
            continue
    return out


def remember_smithy(state: dict, village_key: str, now: float, *, levels: dict[str, int], status: str = "ok") -> None:
    clean: dict[str, int] = {}
    for unit, lvl in (levels or {}).items():
        try:
            clean[str(unit)] = max(0, min(20, int(lvl or 0)))
        except (TypeError, ValueError):
            continue
    state.setdefault("smithy", {})[str(village_key)] = {
        "levels": clean,
        "status": str(status),
        "at": float(now),
    }


def round_trip_seconds(
    distance, tribe, troops: dict, world_speed: float = 1.0, artifact: float = 1.0, ts_level=0
) -> float | None:
    """Out and back at the slowest troop of the row, with artefact and Tournament Square."""
    leg = one_way_seconds(distance, slowest_speed(tribe, troops), world_speed, artifact, ts_level)
    return None if leg is None else 2 * leg


def row_plan_need(
    slot: dict,
    tribe,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level=0,
) -> dict | None:
    """Troops this row ties up to be sent every gap seconds.

    waves = floor(round trip ÷ gap) + 1. The row needs troops × waves; floor(...)
    of those waves are on the road at any time, one more must be home at the click.
    """
    troops = {key: int(value or 0) for key, value in (slot.get("troops") or {}).items() if int(value or 0) > 0}
    trip = round_trip_seconds(slot.get("distance"), tribe, troops, world_speed, artifact, ts_level)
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


def refused_deficit(list_marks: list, home: dict) -> dict:
    """Troops short per unit for whole-list refusals: what those sends needed minus what is home now."""
    short: dict = {}
    for mark in list_marks:
        need = (mark or {}).get("need") if isinstance(mark, dict) else None
        for unit, value in (need or {}).items():
            gap = int(value or 0) - int((home or {}).get(unit) or 0)
            if gap > 0:
                short[unit] = max(short.get(unit, 0), gap)
    return short


def refused_close_count(kept: list, partial: int, deficit: dict, whole_refused: bool) -> int:
    """How many open rows to close from the tail after the game refused sends for lack of troops.

    Rows refused one by one count as they are. A whole-list refusal adds rows from the tail (before the
    ones already counted) until their per-wave troops cover the shortfall, and always at least one: the
    game said no, so fewer open rows is fine but too many is not.
    """
    count = min(max(0, int(partial)), len(kept))
    if whole_refused:
        left = {unit: int(value) for unit, value in (deficit or {}).items() if int(value) > 0}
        extra = 0
        for slot in reversed(kept[: len(kept) - count]):
            if extra >= 1 and all(value <= 0 for value in left.values()):
                break
            extra += 1
            for unit, value in (slot.get("troops") or {}).items():
                if unit in left:
                    left[unit] -= int(value or 0)
        count += extra
    return min(count, len(kept))


def record_row_opened(state: dict, key: str, opened_at: float) -> None:
    """Remember when an oasis row was activated so plan_village does not assume steady-state waves yet."""
    state.setdefault("row_opened_at", {})[str(key)] = float(opened_at)


def record_clearing_wave(
    state: dict,
    village_key: str,
    row_k: str,
    units: dict,
    sent_at: float,
    round_trip: float | None,
    *,
    reopened: bool = False,
) -> None:
    """Remember an in-flight clearing wave so plan_village counts it until it returns home."""
    clean = {str(u): int(v or 0) for u, v in (units or {}).items() if int(v or 0) > 0}
    if not clean or round_trip is None or float(round_trip) <= 0:
        return
    stamp = float(sent_at)
    wave_key = f"{village_key}:{row_k}:{int(stamp * 1000)}"
    state.setdefault("clearing_waves", {})[wave_key] = {
        "village": str(village_key),
        "row_key": str(row_k),
        "reopened": bool(reopened),
        "units": clean,
        "sent_at": stamp,
        "return_at": stamp + float(round_trip),
    }
    try:
        from travian.modules.troop_ledger import record_dispatches
        record_dispatches([{
            "village_id": int(village_key),
            "list_id": int(str(row_k).split(":", 1)[0]) if str(row_k).split(":", 1)[0].isdigit() else None,
            "row_key": str(row_k), "kind": "clear", "troops": clean,
            "sent_at": stamp, "return_at": stamp + float(round_trip),
        }], stamp)
    except Exception as error:
        print(f"farm clear dispatch ledger failed: {type(error).__name__}: {error}", flush=True)


def _clearing_wave_row_key(wave_key: str, wave: dict) -> str | None:
    if wave.get("row_key"):
        return str(wave["row_key"])
    parts = str(wave_key).split(":", 1)
    if len(parts) == 2 and ":" in parts[1]:
        return parts[1].rsplit(":", 1)[0]
    return None


def _sends_tracked_since(state: dict | None) -> float | None:
    if not isinstance(state, dict):
        return None
    val = (state.get("meta") or {}).get("sends_tracked_since")
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _sends_in_window(state: dict, key: str, window_start: float, now: float) -> int:
    stamps = (state.get("row_sends") or {}).get(key) or []
    hi = float(now) + 60.0
    return sum(1 for ts in stamps if window_start < float(ts) <= hi)


def effective_opened_at(state: dict, key: str, now: float, trip: float) -> float | None:
    """When this row was most recently opened if still within its round-trip ramp-up window."""
    raw = (state.get("row_opened_at") or {}).get(key)
    best: float | None = float(raw) if raw is not None else None
    for wave_key, wave in (state.get("clearing_waves") or {}).items():
        if not isinstance(wave, dict):
            continue
        if "reopened" in wave and not wave["reopened"]:
            continue
        if _clearing_wave_row_key(wave_key, wave) != key:
            continue
        sent_at = float(wave.get("sent_at") or 0)
        if sent_at > 0 and (best is None or sent_at > best):
            best = sent_at
    if best is None or float(now) - best >= float(trip):
        return None
    return best


def _max_inflight_waves(trip: float, gap: float) -> int:
    """Physical upper bound on simultaneous waves in flight for a row of round-trip trip.

    In steady state a row sent every ~gap seconds alternates between floor(trip/gap) and
    ceil(trip/gap) waves on the road. Capping recorded sends at floor(trip/gap) drops the
    extra wave whenever a row is in its ceil phase, undercounting owned troops and causing
    total = home + inflight to dip whenever sends leave home.
    """
    min_gap = min(float(gap), float(SEND_EARLIEST_SECONDS))
    if trip <= 0 or min_gap <= 0:
        return 0
    return max(1, math.ceil(float(trip) / min_gap) + 1)


def open_row_inflight_waves(
    slot: dict,
    plan: dict,
    state: dict | None,
    now: float | None,
    *,
    gap: float = PLAN_GAP_SECONDS,
) -> int:
    """In-flight wave count for an active oasis row without inflating newly opened rows.

    - Newly opened row (opened within round_trip): use actual recorded sends if send tracking
      covers since opening; otherwise cap by elapsed-time waves since opening.
    - Steady-state row when send tracking has run for >= round_trip: use actual recorded sends
      in (now - round_trip, now] (capped only at the physical upper bound ceil(trip/min_gap)+1,
      not floor(trip/gap), so ceil-phase waves are never dropped).
    - Cold-start steady-state row (no recent open, tracking not yet >= round_trip): fall back
      to steady-state plan["out"] so restarts do not undercount steady-state lists.
    """
    steady_out = int(plan["out"])
    trip = float(plan["trip"])
    if state is None or now is None or trip <= 0:
        return steady_out
    max_cap = _max_inflight_waves(trip, gap)
    key = row_key(slot)
    now_f = float(now)
    window_start = now_f - trip
    tracked_since = _sends_tracked_since(state)
    opened_at = effective_opened_at(state, key, now_f, trip)
    if opened_at is not None:
        if tracked_since is not None and tracked_since <= opened_at + 60.0:
            return min(max_cap, _sends_in_window(state, key, window_start, now_f))
        elapsed = max(0.0, now_f - opened_at)
        return min(max(steady_out, 1), math.floor(elapsed / gap) + 1)
    if tracked_since is not None and (now_f - tracked_since) >= trip:
        return min(max_cap, _sends_in_window(state, key, window_start, now_f))
    return steady_out


def closed_rows_inflight(
    rows: list,
    state: dict,
    tribe,
    now: float,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level=0,
) -> dict[str, int]:
    """Troops still on the road from recently closed oasis rows (within their return window)."""
    row_sent = state.get("row_sent") or {}
    tracked_since = _sends_tracked_since(state)
    now_f = float(now)
    out: dict[str, int] = {}
    for slot in rows or []:
        if slot.get("active"):
            continue
        key = row_key(slot)
        sent = row_sent.get(key)
        if sent is None:
            continue
        plan = row_plan_need(slot, tribe, gap, world_speed, artifact, ts_level)
        if plan is None:
            continue
        trip = float(plan["trip"])
        age = now_f - float(sent)
        if age < -60.0 or age >= trip:
            continue
        remaining = trip - max(0.0, age)
        if remaining <= 0:
            continue
        window_start = now_f - trip
        opened_at = effective_opened_at(state, key, now_f, trip)
        cap = plan["out"] or 1
        max_cap = _max_inflight_waves(trip, gap)
        if tracked_since is not None and (
            tracked_since <= window_start
            or (opened_at is not None and tracked_since <= opened_at + 60.0)
        ):
            waves_out = min(max_cap, _sends_in_window(state, key, window_start, now_f))
            if waves_out <= 0:
                continue
        else:
            waves_out = min(cap, math.ceil(remaining / gap))
            if opened_at is not None:
                span_start = max(opened_at, window_start)
                if float(sent) < span_start - 60.0:
                    continue
                span = max(0.0, float(sent) - span_start)
                waves_out = min(waves_out, math.floor(span / gap) + 1)
        for unit, value in plan["per_wave"].items():
            out[unit] = out.get(unit, 0) + value * waves_out
    return out


def outbound_clearing_wave(state: dict, row_k: str, now: float) -> dict | None:
    """The latest recorded clearing wave for this row that has not landed on the oasis yet.

    A row closed by the troop plan while its clearing wave is still on the way becomes a
    candidate again. Reopening it before that wave lands must not send a second clearing
    wave: the oasis still shows its animals only because the first wave has not arrived.
    Returns the wave with "lands_at" added, or None.
    """
    key = str(row_k)
    best = None
    for wave_key, wave in (state.get("clearing_waves") or {}).items():
        if not isinstance(wave, dict) or _clearing_wave_row_key(wave_key, wave) != key:
            continue
        sent_at = float(wave.get("sent_at") or 0)
        return_at = float(wave.get("return_at") or 0)
        if sent_at <= 0 or return_at <= sent_at:
            continue
        lands_at = sent_at + (return_at - sent_at) / 2.0
        if sent_at - 60.0 <= float(now) < return_at and (best is None or sent_at > best["sent_at"]):
            best = dict(wave, sent_at=sent_at, lands_at=lands_at, return_at=return_at)
    return best


def can_reuse_clearing_wave(
    wave: dict | None,
    slot: dict,
    closed: dict | None,
    now: float,
) -> bool:
    """Whether an earlier recorded clearing wave may be reused without sending a fresh clear.

    Before the wave lands (now < lands_at) we never send a duplicate clearing wave.
    Once the wave has already landed (now >= lands_at), do NOT reuse it if the row shows
    a red/yellow report from after landing (or unparseable time) or was closed for sword
    after landing: animals remain, so reopening onto that wave would just feed losses.
    """
    if not isinstance(wave, dict):
        return False
    lands_at = float(wave.get("lands_at") or 0.0)
    if lands_at <= 0:
        return False
    if float(now) < lands_at:
        return True
    closed_rec = closed if isinstance(closed, dict) else {}
    if closed_rec.get("reason") in ("sword", "clear_incomplete"):
        closed_at = float(closed_rec.get("at") or 0.0)
        if closed_at <= 0 or closed_at >= lands_at - GRACE_SLACK_SECONDS:
            return False
    if slot_color(slot) in ("red", "yellow"):
        report_at = unix_time(slot.get("raid_at"))
        if report_at is None or report_at >= lands_at - GRACE_SLACK_SECONDS:
            return False
    return True


def clearing_waves_inflight(state: dict, village_key: str, now: float) -> dict[str, int]:
    """Troops currently out on clearing waves for village_key at time now."""
    out: dict[str, int] = {}
    vkey = str(village_key)
    for wave in (state.get("clearing_waves") or {}).values():
        if not isinstance(wave, dict) or str(wave.get("village") or "") != vkey:
            continue
        sent_at = float(wave.get("sent_at") or 0)
        return_at = float(wave.get("return_at") or 0)
        if sent_at - 60.0 <= float(now) < return_at:
            for unit, value in (wave.get("units") or {}).items():
                if int(value or 0) > 0:
                    out[str(unit)] = out.get(str(unit), 0) + int(value)
    return out


def village_inflight_troops(
    rows: list,
    state: dict,
    village_key: str,
    tribe,
    now: float,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level=0,
) -> dict[str, int]:
    """In-flight troops not covered by active oasis rows: waves of recently closed oasis rows.

    Clearing waves are deliberately not counted. They stay away for hours (live 09-3C: 4 waves,
    3036 t4, out 13:52-20:10) and cannot serve the ~10-minute oasis cycle. Counting them made
    plan_total t4 ~5431 while only ~2395 t4 could serve the oasis rows, so the plan kept 214 rows,
    the game refused sends, and the refusal handler closed rows from the tail. The same plan_total
    feeds the dead-farm surplus budget, so probes could spend oasis t4 as well.
    """
    return closed_rows_inflight(
        rows, state, tribe, now, gap=gap, world_speed=world_speed, artifact=artifact, ts_level=ts_level
    )


def substitute_fits(
    base_rows: list,
    candidate: dict,
    tribe,
    total: dict,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    artifact: float = 1.0,
    ts_level=0,
) -> bool:
    """Can candidate open in place of a blocked planned row without passing the reopen margin?

    base_rows: oasis rows that are open now, including rows reopened earlier this round.
    The blocked row itself is not included, so the candidate takes its place in the budget.
    """
    if tribe is None or not total:
        return False
    items = []
    for slot in list(base_rows) + [candidate]:
        plan = row_plan_need(slot, tribe, gap, world_speed, artifact, ts_level)
        if plan is None:
            return False
        items.append((slot, plan))
    need = steady_troop_need(items, gap=gap)
    return all(value <= int(total.get(key, 0) or 0) * (1.0 - REOPEN_HEADROOM) for key, value in need.items())


def alternative_oasis_troops(slot: dict, tribe, oasis_rows: list, budget: dict) -> list[dict]:
    """Equivalent single-cavalry waves using units already sent by this village's oases."""
    troops = {str(u): int(v or 0) for u, v in (slot.get("troops") or {}).items() if int(v or 0) > 0}
    if not troops or tribe not in CAVALRY:
        return []
    cavalry = CAVALRY[tribe]
    if any(u not in cavalry for u in troops):
        return []
    from travian.modules.dead_farm_combat import get_unit_stats

    def stats(u):
        return get_unit_stats(int(tribe), u) or {}

    attack = sum(float(stats(u).get("attack") or 0) * n for u, n in troops.items())
    carry = sum(float(stats(u).get("carry") or 0) * n for u, n in troops.items())
    used = {str(u) for other in oasis_rows for u, n in (other.get("troops") or {}).items()
            if int(n or 0) > 0 and str(u) in cavalry}
    options = []
    for u in cavalry:
        if u not in used or (len(troops) == 1 and u in troops):
            continue
        a = float(stats(u).get("attack") or 0)
        c = float(stats(u).get("carry") or 0)
        if a <= 0 or c <= 0 or int(budget.get(u, 0) or 0) <= 0:
            continue
        size = max(1, math.ceil(attack / a), math.ceil(carry / c))
        if size <= int(budget.get(u, 0) or 0):
            options.append((int(budget[u]), u, {u: size}))
    options.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in options]


def plan_village(
    rows: list,
    tribe,
    home: dict,
    *,
    gap: float = PLAN_GAP_SECONDS,
    world_speed: float = 1.0,
    open_limit: int | None = None,
    artifact: float = 1.0,
    ts_level=0,
    inflight: dict | None = None,
    state: dict | None = None,
    now: float | None = None,
    total_owned: dict | None = None,
    non_oasis_reserved: dict | None = None,
    require_total_owned: bool = False,
    priority_open: set[str] | None = None,
    alternative_troops: dict | None = None,
) -> dict:
    """Which oasis rows of one village fit the troops.

    rows: open rows and candidate rows in list order, then row order. Owned troops
    are estimated as home + the waves of every open row that are on the road.
    Existing open rows are considered first. Remaining candidates are then considered
    in order; a candidate that does not fit is skipped without excluding later ones.
    priority_open rows (verified safe) get capacity before rows that need clearing.
    Candidate rows need a small margin
    so a row is not opened and closed again on small changes; open_limit=0 opens none.
    There is no per-round cap: every off row that fits the troops with the margin opens (open_limit=None).
    """
    plans = []
    for slot in rows:
        plan = row_plan_need(slot, tribe, gap, world_speed, artifact, ts_level)
        if plan is None:
            return {"unread": row_key(slot), "close": [], "open": [], "keep": [], "total": {}}
        plans.append((slot, plan))
    if require_total_owned and not total_owned:
        return {"unread": "troop_snapshot_missing", "close": [], "open": [], "keep": [], "total": {}}
    if total_owned:
        total = {str(key): max(0, int(value or 0)) for key, value in total_owned.items() if int(value or 0) > 0}
    else:
        total = {key: int(value or 0) for key, value in (home or {}).items()}
        for slot, plan in plans:
            if slot.get("active"):
                waves_out = open_row_inflight_waves(slot, plan, state, now, gap=gap)
                for key, value in plan["per_wave"].items():
                    total[key] = total.get(key, 0) + value * waves_out
        for key, value in (inflight or {}).items():
            if int(value or 0) > 0:
                total[key] = total.get(key, 0) + int(value)
    if non_oasis_reserved:
        oasis_budget = {
            key: max(0, int(value or 0) - int(non_oasis_reserved.get(key, 0) or 0))
            for key, value in total.items()
        }
    else:
        oasis_budget = dict(total)
    used: dict[str, int] = {}
    kept_plans: list[tuple[dict, dict]] = []
    keep, close, opened = [], [], []

    # Existing open rows keep their troops whenever the village can still afford them.
    # A closer closed row never displaces an affordable open row: that closed row may
    # still need clearing, and closing used to cancel the planned replacements as well.
    skipped_unsendable: list = []
    over = False
    for slot, plan in plans:
        if not slot.get("active"):
            continue
        trial = steady_troop_need(kept_plans + [(slot, plan)], gap=gap)
        if not over and all(value <= oasis_budget.get(key, 0) for key, value in trial.items()):
            used = trial
            kept_plans.append((slot, plan))
            keep.append(slot)
            continue
        over = True
        close.append(slot)

    # Only remaining capacity opens more rows. Each unit has its own budget, so one
    # unsuitable candidate must not prevent a later candidate using spare units.
    rewrites: dict[str, dict] = {}
    alternatives = alternative_troops or {}

    def fits(trial):
        return all(value <= oasis_budget.get(key, 0) * (1.0 - REOPEN_HEADROOM) for key, value in trial.items())

    if not close:
        candidates = [(slot, plan) for slot, plan in plans if not slot.get("active")]
        if priority_open:
            candidates.sort(key=lambda item: 0 if row_key(item[0]) in priority_open else 1)

        def try_open(slot, plan):
            nonlocal used
            trial = steady_troop_need(kept_plans + [(slot, plan)], gap=gap)
            if not fits(trial):
                return False
            used = trial
            kept_plans.append((slot, plan))
            keep.append(slot)
            opened.append(slot)
            return True

        deferred = []
        safe_deferred = []

        def apply_alternatives(items):
            # Safe rows whose configured units are exhausted may use another cavalry
            # unit that this village already uses for oases. The caller persists the
            # proposed troops through the write gateway before opening the row.
            remaining = []
            for slot, plan in items:
                k = row_key(slot)
                changed = False
                if open_limit is None or len(opened) < open_limit:
                    options = alternatives.get(k) or []
                    for troops in options:
                        alt = row_plan_need(dict(slot, troops=troops), tribe, gap, world_speed, artifact, ts_level)
                        if alt is not None and try_open(slot, alt):
                            rewrites[k] = dict(troops)
                            changed = True
                            break
                if not changed:
                    remaining.append((slot, plan))
            return remaining

        safe_done = False
        for index, (slot, plan) in enumerate(candidates):
            is_safe = bool(priority_open and row_key(slot) in priority_open)
            if not is_safe and not safe_done:
                safe_done = True
                deferred.extend(apply_alternatives(safe_deferred))
                safe_deferred = []
            if open_limit is not None and len(opened) >= open_limit:
                break
            if try_open(slot, plan):
                continue
            alone = steady_troop_need([(slot, plan)], gap=gap)
            if not fits(alone):
                skipped_unsendable.append(slot)
            if is_safe:
                safe_deferred.append((slot, plan))
            elif row_key(slot) in alternatives:
                # Clearing candidates are allocated nearest first. A row whose raid
                # units do not fit can still be cleared and reopened with spare units.
                deferred.extend(apply_alternatives([(slot, plan)]))
            else:
                deferred.append((slot, plan))
        if not safe_done:
            deferred.extend(apply_alternatives(safe_deferred))
        for k in rewrites:
            skipped_unsendable = [slot for slot in skipped_unsendable if row_key(slot) != k]

    keep.sort(key=lambda slot: rows.index(slot))
    last = keep[-1] if keep else None
    return {
        "unread": None,
        "keep": keep,
        "close": close,
        "open": opened,
        "total": total,
        "oasis_budget": oasis_budget,
        "used": used,
        "skipped_unsendable": skipped_unsendable,
        "rewrites": rewrites,
        "last": None if last is None else {"list_id": last["list_id"], "order": last.get("order")},
    }


# ---------------------------------------------------------------- 11 minutes


def overdue_rows(rows: list, state: dict, now: float) -> list[tuple[dict, float]]:
    """Open oasis rows not sent for more than 11 minutes, with their age in seconds."""
    late = []
    for slot in rows:
        if not slot.get("active"):
            continue
        # A row the bot closed (sword, plan) is not due, even if the page still shows it on.
        if row_key(slot) in (state.get("closed") or {}):
            continue
        sent = state["row_sent"].get(row_key(slot))
        if sent is None:
            continue
        age = now - float(sent)
        if age > ROW_LIMIT_SECONDS:
            late.append((slot, age))
    return late


def sword_event_seen(state: dict, kind: str, key: str, raid_at) -> bool:
    """Has this sword event been notified? One notice per row and report.

    The report time is read as a unix time from the page data, or as HH:MM:SS from the drawn
    row when the list is expanded. The same report can therefore show up in both forms, which
    used to look like a new event and notify again. Either form matching counts as seen.
    """
    prefix = f"{kind}:{key}:"
    stamp = _stamp_text(raid_at)
    seen = [mark[len(prefix):] for mark in state["notified"] if mark.startswith(prefix)]
    if not seen:
        return False
    if stamp in seen:
        return True
    # Mixed forms (unix vs clock) for the same row: treat as the same report unless both are
    # unix times and differ.
    if stamp.isdigit():
        # A unix time not seen before is a new report.
        return not any(item.isdigit() for item in seen)
    if stamp and all(not item.isdigit() for item in seen):
        # Clock times only: a different clock is a different report.
        return False
    # One side is a clock and the other unix: the same report read two ways.
    return True


def sword_event_mark(state: dict, kind: str, key: str, raid_at, now: float) -> None:
    state["notified"][f"{kind}:{key}:{_stamp_text(raid_at)}"] = now


def _stamp_text(raid_at) -> str:
    text = str(raid_at or "").strip()
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number > 1_000_000_000 else text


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


# ---------------------------------------------------------------- send clock


def pick_send_target(sent_at: float, rng=random) -> float:
    return float(sent_at) + rng.uniform(SEND_EARLIEST_SECONDS, SEND_TARGET_LATEST_SECONDS)


def _append_send_stamp(stamps: list, sent_at: float) -> list[float]:
    cutoff = sent_at - ROW_SENDS_KEEP_SECONDS
    cleaned = sorted(float(ts) for ts in stamps if float(ts) > cutoff)
    if not any(abs(ts - sent_at) < 0.5 for ts in cleaned):
        cleaned.append(sent_at)
        cleaned.sort()
    return cleaned


def record_sent(state: dict, keys, sent_at: float, rng=random, *, track_send: bool = True) -> None:
    stamp = float(sent_at)
    if track_send and keys:
        meta = state.setdefault("meta", {})
        if "sends_tracked_since" not in meta:
            meta["sends_tracked_since"] = stamp
    sends_map = state.setdefault("row_sends", {}) if track_send else None
    for key in keys:
        state["row_sent"][key] = stamp
        state["row_target"][key] = pick_send_target(stamp, rng)
        if sends_map is not None:
            sends_map[key] = _append_send_stamp(sends_map.get(key) or [], stamp)


def seed_row_clock(state: dict, rows_by_list: dict, list_last_sent: dict, now: float, rng=random) -> None:
    """Rows with no clock yet take their list's last send, when that is recent."""
    for list_id, rows in rows_by_list.items():
        stamp = (list_last_sent or {}).get(str(list_id))
        try:
            stamp = float(stamp) if stamp is not None else None
        except (TypeError, ValueError):
            stamp = None
        if stamp is None or now - stamp > ROW_LIMIT_SECONDS:
            continue
        for slot in rows:
            key = row_key(slot)
            if slot.get("active") and key not in state["row_sent"]:
                record_sent(state, [key], stamp, rng, track_send=False)


def _row_times(state: dict, key: str) -> tuple[float | None, float | None]:
    sent = state["row_sent"].get(key)
    if sent is None:
        return None, None
    target = state["row_target"].get(key)
    sent = float(sent)
    if target is None or not (sent + SEND_EARLIEST_SECONDS <= float(target) <= sent + SEND_TARGET_LATEST_SECONDS):
        target = sent + SEND_EARLIEST_SECONDS
    return sent, float(target)


def live_rows(rows: list, blocked=()) -> list:
    return [
        slot for slot in rows
        if slot.get("active") and slot.get("slot_id") is not None and row_key(slot) not in blocked
    ]


STRAGGLER_COALESCE_MARGIN_SECONDS = 10.0


def list_coalesce_wait(
    open_rows: list,
    state: dict,
    now: float,
    *,
    margin: float = STRAGGLER_COALESCE_MARGIN_SECONDS,
) -> float | None:
    """If due rows can wait safely for slightly later rows in the same list, return that wake time.

    Prevents a 1-row straggler (e.g. opened or retried 10-30 s earlier than the main batch) from
    sending alone and staying permanently desynchronized, while guaranteeing no due row waits
    within 'margin' seconds of SEND_HARD_SECONDS (10:50).
    """
    if len(open_rows) <= 1:
        return None
    due_hard: float | None = None
    waiting_earliests: list[float] = []
    for slot in open_rows:
        sent, target = _row_times(state, row_key(slot))
        if sent is None:
            return None
        hard = sent + SEND_HARD_SECONDS
        if now >= target or now >= hard:
            due_hard = hard if due_hard is None else min(due_hard, hard)
        elif now - sent < SEND_EARLIEST_SECONDS:
            waiting_earliests.append(sent + SEND_EARLIEST_SECONDS)
    if due_hard is None or not waiting_earliests:
        return None
    cap = due_hard - margin
    catchable = [e for e in waiting_earliests if now < e <= cap]
    if not catchable:
        return None
    return max(catchable)


def schedule_sends(rows_by_list: dict, state: dict, now: float, *, blocked=()) -> list[dict]:
    """Lists to send now, most urgent first.

    A row is due at its random target (10:00-10:40), at 10:50 at the latest, or at
    once when it has no clock. When a list sends, its other rows that are past 10:00
    go along, so a list's rows stay together and no row leaves before 10:00.
    If a few straggler rows are due slightly before the rest of the same list reaches
    10:00 and can safely wait with margin before 10:50, hold the list briefly so all
    rows re-synchronize into one batch.
    """
    batches = []
    for list_id, rows in rows_by_list.items():
        open_rows = live_rows(rows, blocked)
        if not open_rows:
            continue
        if list_coalesce_wait(open_rows, state, now) is not None:
            continue
        due, ready = [], []
        deadline = None
        for slot in open_rows:
            key = row_key(slot)
            sent, target = _row_times(state, key)
            if sent is None:
                due.append(slot)
                # Treat never-sent active rows as one full cadence overdue so they are not
                # permanently sorted behind overdue lists and starved by oasis preemption.
                never_sent_dl = now - SEND_HARD_SECONDS
                deadline = never_sent_dl if deadline is None else min(deadline, never_sent_dl)
                continue
            hard = sent + SEND_HARD_SECONDS
            if now >= target or now >= hard:
                due.append(slot)
                deadline = hard if deadline is None else min(deadline, hard)
            elif now - sent >= SEND_EARLIEST_SECONDS:
                ready.append(slot)
        if due:
            batches.append({"list_id": str(list_id), "slots": due + ready, "deadline": deadline})
    batches.sort(key=lambda item: item["deadline"])
    return batches


HELD_POLL_SECONDS = 5


def next_send_at(rows_by_list: dict, state: dict, now: float, *, blocked=(), refresh: float = 60.0) -> float:
    """When the send lane must wake next; at most 'refresh' seconds away, so new rows are seen.

    A held row that is due is looked at again every few seconds, so it goes as soon as the hold ends.
    """
    soonest = now + refresh
    for rows in rows_by_list.values():
        unblocked = live_rows(rows, blocked)
        coalesce = list_coalesce_wait(unblocked, state, now)
        if coalesce is not None:
            soonest = min(soonest, coalesce)
            for slot in live_rows(rows):
                if row_key(slot) in blocked:
                    sent, target = _row_times(state, row_key(slot))
                    when = now if sent is None else target
                    soonest = min(soonest, max(when, now + HELD_POLL_SECONDS))
            continue
        for slot in live_rows(rows):
            sent, target = _row_times(state, row_key(slot))
            when = now if sent is None else target
            if row_key(slot) in blocked:
                when = max(when, now + HELD_POLL_SECONDS)
            soonest = min(soonest, when)
    return max(now, soonest)


def late_rows(rows_by_list: dict, state: dict, now: float) -> list[tuple[dict, float]]:
    """Open rows of any list whose last send is more than 11 minutes ago."""
    late = []
    for rows in rows_by_list.values():
        late.extend(overdue_rows(rows, state, now))
    return late


def check_send_body(body, list_id, wanted, *, allow_whole_list: bool = False) -> dict:
    """Decide whether a farm-list send request may leave.

    Only this list, and only the rows in wanted. A request that names a list but
    no rows sends the whole list; that is allowed only when the caller says the
    whole list is exactly what it wants.
    """
    wanted = {str(item) for item in wanted}
    if not isinstance(body, dict):
        return {"ok": False, "why": "unreadable body"}
    lists = body.get("lists")
    if not isinstance(lists, list) or not lists:
        return {"ok": False, "why": "no lists in body"}
    seen: set[str] = set()
    whole = False
    for item in lists:
        if not isinstance(item, dict):
            return {"ok": False, "why": "unreadable list"}
        named = item.get("id", item.get("listId", item.get("farmListId")))
        if str(named) != str(list_id):
            return {"ok": False, "why": f"other list {named}"}
        picked = None
        for field in ("targets", "slots", "slotIds", "targetIds", "selected"):
            if field in item:
                picked = item[field]
                break
        if picked is None:
            whole = True
            continue
        if not isinstance(picked, list):
            return {"ok": False, "why": "unreadable rows"}
        for entry in picked:
            if isinstance(entry, dict):
                entry = entry.get("id", entry.get("slotId", entry.get("targetId")))
            seen.add(str(entry))
    if whole:
        if allow_whole_list:
            return {"ok": True, "whole": True, "rows": sorted(wanted)}
        return {"ok": False, "why": "whole list", "whole": True}
    if not seen:
        return {"ok": False, "why": "no rows"}
    extra = seen - wanted
    if extra:
        return {"ok": False, "why": f"extra rows {sorted(extra)[:5]}"}
    return {"ok": True, "whole": False, "rows": sorted(seen)}


def body_shape(body) -> str:
    """Keys of a send request, without values, for the log."""
    if not isinstance(body, dict):
        return type(body).__name__
    lists = body.get("lists")
    first = lists[0] if isinstance(lists, list) and lists and isinstance(lists[0], dict) else {}
    return f"keys={sorted(body)} list_keys={sorted(first)}"


def merge_clocks(current: dict, ours: dict) -> dict:
    """Merge two copies of the rules state's send clocks: the later send wins."""
    merged_sent = dict(current.get("row_sent") or {})
    merged_target = dict(current.get("row_target") or {})
    for key, stamp in (ours.get("row_sent") or {}).items():
        if key not in merged_sent or float(stamp) > float(merged_sent[key]):
            merged_sent[key] = float(stamp)
            if key in (ours.get("row_target") or {}):
                merged_target[key] = ours["row_target"][key]
            else:
                merged_target.pop(key, None)
    grace = dict(current.get("grace") or {})
    for key, value in (ours.get("grace") or {}).items():
        old = grace.get(key)
        if old is None or float(value.get("sent_at") or 0) > float(old.get("sent_at") or 0):
            grace[key] = value
        elif float(value.get("sent_at") or 0) == float(old.get("sent_at") or 0) and old.get("pending") and not value.get("pending"):
            grace[key] = value
    merged_sends: dict[str, list[float]] = {}
    all_send_keys = set((current.get("row_sends") or {}).keys()) | set((ours.get("row_sends") or {}).keys())
    for key in all_send_keys:
        combined = list((current.get("row_sends") or {}).get(key) or []) + list((ours.get("row_sends") or {}).get(key) or [])
        if not combined:
            continue
        floats = sorted(float(ts) for ts in combined)
        cutoff = floats[-1] - ROW_SENDS_KEEP_SECONDS
        dedup: list[float] = []
        for ts in floats:
            if ts <= cutoff:
                continue
            if not dedup or ts - dedup[-1] >= 0.5:
                dedup.append(ts)
        if dedup:
            merged_sends[key] = dedup
    merged_meta = dict(current.get("meta") or {})
    ours_meta = ours.get("meta") or {}
    for k, v in ours_meta.items():
        if k == "sends_tracked_since":
            if v is not None:
                old_v = merged_meta.get(k)
                merged_meta[k] = float(v) if old_v is None else min(float(old_v), float(v))
        elif k not in merged_meta:
            merged_meta[k] = v
    return {
        "row_sent": merged_sent,
        "row_target": merged_target,
        "grace": grace,
        "row_sends": merged_sends,
        "meta": merged_meta,
    }


def stamp_grace_sends(state: dict, keys, sent_at: float, arrivals: dict) -> None:
    """A reopened row whose single send did not go out gets its grace clock from the next real send."""
    for key in keys:
        grace = state["grace"].get(key)
        if grace and grace.get("pending"):
            arrive = arrivals.get(key)
            if arrive is None and grace.get("leg") is not None:
                arrive = float(sent_at) + float(grace["leg"])
            state["grace"][key] = {"sent_at": float(sent_at), "arrive": arrive or float(sent_at)}


def open_grace(state: dict, slot: dict, opened_at: float, leg: float | None = None) -> None:
    """Grace for a row just switched on: old swords wait until its first send has landed."""
    state["grace"][row_key(slot)] = {"sent_at": float(opened_at), "arrive": None, "pending": True, "leg": leg}


def start_grace(
    state: dict, slot: dict, sent_at: float, arrive: float | None, tribe=None, world_speed: float = 1.0
) -> None:
    if arrive is None:
        leg = one_way_seconds(slot.get("distance"), slowest_speed(tribe, slot.get("troops") or {}), world_speed)
        arrive = sent_at + leg if leg else None
    state["grace"][row_key(slot)] = {"sent_at": sent_at, "arrive": arrive or sent_at}


# ---------------------------------------------------------------- alerts


ALERT_TITLES = {
    "sword": "非綠洲羊單黃/紅劍，已關掉該列",
    "oasis_red": "綠洲列清兵後仍紅劍，已關掉該列",
    "oasis_yellow": "綠洲列黃劍（有死兵）",
    "oasis_animals": "送單前發現綠洲有野獸，已停發並關閉",
    "ownership": "所有權變更被遊戲停用（未動）",
    "overdue": "羊單列超過 11 分鐘未發",
    "skipped": "羊單或列被跳過",
    "row_failed": "羊單送出時有列沒發出",
    "clear_blocked": "清兵波未派",
    "clear_over_cap": "綠洲野獸過多，超過清兵上限（未派清兵）",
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


def apply_runtime_overrides(overrides: dict | None) -> dict:
    """Apply runtime farm/oasis parameter overrides from runtime_config cleanly."""
    global SEND_EARLIEST_SECONDS, SEND_TARGET_LATEST_SECONDS, SEND_HARD_SECONDS
    global PLAN_GAP_SECONDS, REOPEN_HEADROOM, CLEAR_STEADY_MARGIN
    if not overrides:
        return {}
    applied: dict = {}
    if "send_earliest_sec" in overrides and overrides["send_earliest_sec"] is not None:
        SEND_EARLIEST_SECONDS = int(overrides["send_earliest_sec"])
        applied["send_earliest_sec"] = SEND_EARLIEST_SECONDS
    if "send_latest_sec" in overrides and overrides["send_latest_sec"] is not None:
        SEND_TARGET_LATEST_SECONDS = int(overrides["send_latest_sec"])
        applied["send_latest_sec"] = SEND_TARGET_LATEST_SECONDS
    if ("send_earliest_sec" in applied) or ("send_latest_sec" in applied):
        span = max(0, SEND_TARGET_LATEST_SECONDS - SEND_EARLIEST_SECONDS)
        PLAN_GAP_SECONDS = SEND_EARLIEST_SECONDS + round(span * 0.4)
    if "send_hard_sec" in overrides and overrides["send_hard_sec"] is not None:
        SEND_HARD_SECONDS = int(overrides["send_hard_sec"])
        applied["send_hard_sec"] = SEND_HARD_SECONDS
    if "reopen_headroom" in overrides and overrides["reopen_headroom"] is not None:
        REOPEN_HEADROOM = float(overrides["reopen_headroom"])
        applied["reopen_headroom"] = REOPEN_HEADROOM
    if "clear_steady_margin" in overrides and overrides["clear_steady_margin"] is not None:
        CLEAR_STEADY_MARGIN = float(overrides["clear_steady_margin"])
        applied["clear_steady_margin"] = CLEAR_STEADY_MARGIN
    if "stage2_max_loss_rate" in overrides and overrides["stage2_max_loss_rate"] is not None:
        from travian.modules import oasis_combat as _oc
        _oc.STAGE2_MAX_LOSS_RATE = float(overrides["stage2_max_loss_rate"])
        applied["stage2_max_loss_rate"] = _oc.STAGE2_MAX_LOSS_RATE
    return applied
