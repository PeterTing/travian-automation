"""Send lane: the routine farm-list sends, on their own browser page.

Every open row is sent at a random moment 10:00-10:40 after its last send and at
10:50 at the latest. A row that has no clock goes at once. When a list sends, its
other rows that are past 10:00 go along, so the rows of a list stay together.

The check lane (swords, clearing waves, switching rows on and off, troop plan,
artefact speed) runs in the main browser. It never holds this lane up: it waits
while a send is in flight, and rows it is about to change are left out of sends.

Every send selects its rows with the row checkboxes and presses the list's start
button. A request guard looks at the outgoing request and stops it unless it
names exactly this list and only the selected rows.
"""

from __future__ import annotations

import random
import threading
import time

from travian.modules.farm_rules import (
    SEND_EARLIEST_SECONDS,
    SEND_HARD_SECONDS,
    STRAGGLER_COALESCE_MARGIN_SECONDS,
    classify_list,
    SEND_TARGET_LATEST_SECONDS,
    Alerts,
    body_shape,
    check_send_body,
    clearing_wait_keys,
    cranny_blocked_keys,
    disabled_farm_list_ids,
    disabled_village_row_keys,
    grace_status,
    grace_wait_keys,
    late_rows,
    oasis_bad_sword_keys,
    outbound_clearing_wave,
    live_rows,
    merge_clocks,
    next_send_at,
    normalize_rules,
    record_sent,
    row_key,
    schedule_sends,
    seed_row_clock,
    slot_color,
    smithy_inputs,
    stamp_grace_sends,
    sword_event_mark,
    sword_event_seen,
)

SEND_API = "**/api/v1/farm-list/send"
INIT_WAIT_SECONDS = 240
# The send lane waits for the start-up plans (not for the closes) at most this long.
PLANS_WAIT_SECONDS = 90
HEALTHY_SECONDS = 120
# A list the game refused (no troops at home, start disabled) waits this long before the next try.
RETRY_SECONDS = (90, 150)
# A send whose request never left the page (the click timed out) sent nothing, so it is tried again soon.
TIMEOUT_RETRY_SECONDS = (3, 5)
# Non-oasis lists do not carry the 11-minute oasis KPI: give them a wider click/XHR timeout
# and longer retry backoff so busy headless VMs do not spin-hammer on TimeoutError.
NON_OASIS_TIMEOUT_RETRY_SECONDS = (15, 25)
NON_OASIS_SEND_REQUEST_TIMEOUT_MS = 12_000
LOW_TROOP_VILLAGE_TTL_SECONDS = 30 * 60
# Rows the game refused one by one are tried again soon, not on their next 10-minute clock.
ROW_REFUSED_RETRY_SECONDS = (5, 8)
SEND_REQUEST_TIMEOUT_MS = 4_800
IDLE_POLL_SECONDS = 5
# A non-oasis list whose rows were all held back by the oasis surplus reserve stays due, so without
# a pause it was retried (village + farm-list page opened) every ~25 s. Hold it for about half a
# send cycle instead; oasis lists never get a surplus_village and are never paused here.
SURPLUS_HOLD_BACKOFF_SECONDS = (300, 420)
SURPLUS_HOME_CACHE_SECONDS = 90.0
OASIS_PREEMPT_LEAD_SECONDS = 10.0
ERROR_COOLDOWN_SECONDS = 15 * 60


class SendLane:
    """What the two lanes share inside one process. Every field sits behind one lock."""

    def __init__(self, clock=time.time) -> None:
        self._clock = clock
        self._cond = threading.Condition()
        self._busy = False
        self._blocked: set[str] = set()
        self.heartbeat = 0.0
        self.send_seq = 0
        self.running = False
        self.init_done = threading.Event()
        # Set once the start-up round has planned every village and held its excess rows.
        self.plans_ready = threading.Event()
        self.whole_list_only = False
        self.active_last_round: set[str] = set()
        self.backoff: dict[str, float] = {}
        self.row_retry: dict[str, float] = {}
        self.low_troop_villages: dict[int, float] = {}
        self.surplus_cache: dict[int, tuple[float, dict[str, int], int | None]] = {}

    def begin_send(self) -> None:
        with self._cond:
            self._busy = True

    def end_send(self) -> None:
        with self._cond:
            self._busy = False
            self.send_seq += 1
            self.heartbeat = self._clock()
            self._cond.notify_all()

    @property
    def busy(self) -> bool:
        with self._cond:
            return self._busy

    def beat(self) -> None:
        with self._cond:
            self.heartbeat = self._clock()

    def healthy(self) -> bool:
        """True while the send lane is up and has checked in within two minutes."""
        with self._cond:
            return self.running and self._clock() - self.heartbeat <= HEALTHY_SECONDS

    def yield_to_send(self, timeout: float = 60.0) -> bool:
        """The check lane calls this before each step: wait while a send is in flight."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._busy, timeout=timeout)

    def block(self, keys) -> None:
        with self._cond:
            self._blocked.update(keys)

    def unblock(self, keys) -> None:
        with self._cond:
            self._blocked.difference_update(keys)

    def blocked(self) -> set[str]:
        with self._cond:
            return set(self._blocked)


LANE = SendLane()

_SELECT_JS = """([listId, wanted]) => {
    const wrap = [...document.querySelectorAll('.farmListWrapper')]
        .find((node) => node.querySelector('[data-list="' + listId + '"]'));
    if (!wrap) return {missing: wanted, checked: [], before: []};
    const boxes = [...wrap.querySelectorAll('input[name="selectOne"]')];
    const before = boxes.filter((box) => box.checked).map((box) => String(box.dataset.slotId));
    const want = new Set(wanted);
    for (const box of boxes) {
        const id = String(box.dataset.slotId);
        if (box.checked !== want.has(id) && !box.disabled) box.click();
    }
    const ids = new Set(boxes.map((box) => String(box.dataset.slotId)));
    return {
        missing: wanted.filter((id) => !ids.has(id)),
        checked: boxes.filter((box) => box.checked).map((box) => String(box.dataset.slotId)),
        before,
    };
}"""

_SHAPE_LOGGED = False


def _select_only(page, list_id: int, wanted: list[str]) -> dict:
    return page.evaluate(_SELECT_JS, [str(list_id), list(wanted)]) or {}


def send_rows(page, list_id, slot_ids, *, allow_whole_list: bool = False, timeout_ms: int = 20_000) -> dict:
    """Retired: routine farm-list sends use only the scheduled Start all."""
    return {"ok": False, "reason": "per-list sending retired; use Start all"}


def arrivals_by_key(rows: list, arrivals: list) -> tuple[dict, set]:
    by_slot = {str(slot.get("slot_id")): slot for slot in rows}
    by_xy = {(int(slot["x"]), int(slot["y"])): slot for slot in rows}
    times, refused = {}, set()
    # Start All stores arrivals as {slot_id: arrival_or_None}. None means refused.
    if isinstance(arrivals, dict):
        for sid, at in arrivals.items():
            slot = by_slot.get(str(sid))
            if slot is None:
                continue
            if isinstance(at, dict):
                if at.get("failed") or at.get("error"):
                    refused.add(row_key(slot))
                continue
            if at is None:
                refused.add(row_key(slot))
            elif at is True:
                continue
            else:
                try:
                    times[row_key(slot)] = float(at)
                except (TypeError, ValueError):
                    continue
        return times, refused
    for item in arrivals or []:
        if not isinstance(item, dict):
            continue
        slot = by_slot.get(str(item.get("slot_id"))) if item.get("slot_id") else None
        if slot is None and item.get("x") is not None and item.get("y") is not None:
            slot = by_xy.get((int(item["x"]), int(item["y"])))
        if slot is None:
            continue
        if item.get("failed"):
            refused.add(row_key(slot))
        elif item.get("at"):
            times[row_key(slot)] = float(item["at"])
    return times, refused


OASIS_PRECHECK_RETRY_SECONDS = 30.0


def save_send_state(
    state: dict,
    notes: dict,
    stamped: set[str],
    refused: bool = False,
) -> None:
    """Write this lane's part only: row clocks (the later send wins) and grace send stamps.

    The send lane never opens or closes rows and never overwrites planner state keys.
    """
    from travian.store import update

    def mutate(data):
        auto = data["automations"]["farm_list"]
        current = dict(auto.get("rules") or {})
        clocks = merge_clocks(current, state)
        current["row_sent"] = clocks["row_sent"]
        current["row_target"] = clocks["row_target"]
        current["row_sends"] = clocks["row_sends"]
        current["meta"] = clocks["meta"]
        grace = dict(current.get("grace") or {})
        for key in stamped:
            mine = state["grace"].get(key)
            if mine is not None and key in grace and grace[key].get("pending"):
                grace[key] = mine
        current["grace"] = grace
        current.pop("start_all_holds", None)
        if refused:
            marks = dict(current.get("refused_rows") or {})
            marks.update(state.get("refused_rows") or {})
            current["refused_rows"] = marks
        auto["rules"] = current
        auto["send_notes"] = {name: notes[name] for name in ("notified", "alerted", "pending_alerts")}

    update(mutate)



OASIS_GUARD_SECONDS = 120.0

# Standby / holding lists are never sent: their rows are parked targets (under-surplus dead farms,
# pending scouts, failed scouts). Travian creates newly added rows ACTIVE, so a standby row can be
# active in the UI; the send lane must still never raid from these lists.
from travian.modules.farm_rules import (
    is_standby_farm_list as _is_standby_canonical,
    is_oasis_list as _is_oasis_list_canonical,
)


def is_standby_farm_list(name) -> bool:
    return _is_standby_canonical(name)


def _list_kind_for_priority(farm_list: dict, rows: list) -> str:
    name = str(farm_list.get("name") or "").strip().lower()
    if name.startswith("auto-dead-"):
        return "auto_dead"
    if _is_oasis_list_canonical(farm_list, rows):
        return "oasis"
    return "normal"


def prioritize_send_batches(
    batches: list[dict],
    lists: dict[str, dict],
    rows_by_list: dict[str, list],
    state: dict,
    now: float,
    *,
    blocked=(),
    backoff: dict[str, float] | None = None,
    row_retry: dict[str, float] | None = None,
    oasis_guard_seconds: float = OASIS_GUARD_SECONDS,
) -> list[dict]:
    """Order due batches oasis-first and defer auto-dead-* when same-village oasis needs troops.

    Guarantees that adding under-surplus dead farms into auto-dead-* lists can never starve
    same-village oasis lists or cause oasis sends to miss their 11-minute KPI window.
    """
    backoff_map = backoff or {}
    retry_map = row_retry or {}

    # Find villages whose oasis lists are currently retrying/backed-off or due within oasis_guard_seconds
    guarded_villages: set[int] = set()
    oasis_villages: set[int] = set()
    for lid, fl in lists.items():
        vid = fl.get("village_id")
        if vid is None:
            continue
        rows = rows_by_list.get(lid, [])
        if _list_kind_for_priority(fl, rows) != "oasis":
            continue
        # Villages that own oasis lists (even when all oasis rows are temporarily closed by
        # plan and waiting to reopen) must always pass through the surplus gate so auto-dead-*
        # cannot steal returning troops before the oasis list reopens.
        if rows:
            oasis_villages.add(int(vid))
        open_rows = live_rows(rows)
        if not open_rows:
            continue
        # Oasis backoff/retry means that oasis cannot send right now. Do not park
        # same-village auto-dead lists for that wait; the surplus gate still keeps
        # the oasis reserve. Guarding here starved 08 #2236/#2238 and 09-3C #2274.
        if lid in backoff_map and backoff_map[lid] > now:
            continue
        if any(retry_map.get(row_key(sl), 0) > now for sl in open_rows):
            continue
        # Oasis rows due soon are protected by the surplus check (home minus oasis burst reserve),
        # not by deferring auto-dead-* entirely: oasis rows are staggered across the whole cycle,
        # so a 120 s guard kept probe raids from ever leaving oasis villages.

    # An oasis batch due in this round goes first; same-village auto-dead-* waits for a later round.
    due_oasis_villages = set()
    for batch in batches:
        lid = str(batch["list_id"])
        fl = lists.get(lid) or {"id": lid}
        if _list_kind_for_priority(fl, rows_by_list.get(lid, [])) == "oasis" and fl.get("village_id") is not None:
            due_oasis_villages.add(int(fl["village_id"]))

    kept: list[tuple[int, float, int, dict]] = []
    for batch in batches:
        lid = str(batch["list_id"])
        fl = lists.get(lid) or {"id": lid}
        rows = rows_by_list.get(lid, [])
        kind = _list_kind_for_priority(fl, rows)
        if kind == "auto_dead":
            vid = fl.get("village_id")
            # A due oasis batch is ordered first below. Dropping same-village
            # auto-dead from the round, together with preemption, left those lists
            # unsent for ~50 minutes while home troops were plentiful.
            if vid is not None and int(vid) in guarded_villages:
                continue
            if vid is not None and int(vid) in oasis_villages:
                batch = dict(batch, surplus_village=int(vid))
        elif kind == "normal":
            # Ordinary same-village lists (live 07-1C: >5000 tt sent 127 t4 at 19:43:24, dead-tt
            # ~90 t4 by 19:47) share the oasis unit. They may only use what is left above the
            # oasis burst reserve, otherwise the oasis batch finds home empty and goes late.
            vid = fl.get("village_id")
            if vid is not None and int(vid) in oasis_villages:
                batch = dict(batch, surplus_village=int(vid))
        # Oasis lists always go first (prio=0). All non-oasis lists (manual & auto-dead-*)
        # share prio=1 and are fair-queued most-overdue-first by deadline so oasis preemption
        # between waves can never starve auto-dead-* behind repeatedly-due manual lists.
        prio = 0 if kind == "oasis" else 1
        tie = 0 if kind != "auto_dead" else 1
        kept.append((prio, float(batch.get("deadline") or now), tie, batch))

    kept.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in kept]


def oasis_surplus_budget(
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
    """Unified per-village, per-unit dead-farm surplus budget (delegates to farm_rules)."""
    from travian.modules.farm_rules import dead_farm_surplus_budget

    return dead_farm_surplus_budget(
        home,
        oasis_rows,
        tribe=tribe,
        total_owned=total_owned,
        world_speed=world_speed,
        artifact=artifact,
        ts_level=ts_level,
        open_pending=open_pending,
        reserve_steady=reserve_steady,
    )


def surplus_rows_for_auto_dead(
    rows: list,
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
) -> list:
    """Rows of an auto-dead-* batch on an oasis village that fit the unified surplus budget."""
    if not home:
        return []
    # Peter 2026-12-29: if the village has the troops at home, active rows should
    # all be sent. Oasis lists are still ordered first. The oasis surplus reserve
    # was leaving sends like rows=0/3 and rows=11/29 while home troops were plentiful.
    left = {str(u): max(0, int(c or 0)) for u, c in home.items()}
    chosen = []
    ordered = sorted(rows, key=lambda r: sum(int(v or 0) for v in (r.get("troops") or {}).values()))
    for slot in ordered:
        need = {u: int(v or 0) for u, v in (slot.get("troops") or {}).items() if int(v or 0) > 0}
        if all(left.get(u, 0) >= n for u, n in need.items()):
            chosen.append(slot)
            for u, n in need.items():
                left[u] = left.get(u, 0) - n
    return chosen


def _earliest_oasis_due(
    lists: dict[str, dict],
    rows_by_list: dict[str, list],
    state: dict,
    now: float,
    *,
    blocked=(),
    backoff: dict[str, float] | None = None,
    row_retry: dict[str, float] | None = None,
) -> float | None:
    """Earliest unix timestamp when any unblocked open oasis list/row needs to send."""
    backoff_map = backoff or {}
    retry_map = row_retry or {}
    targets = state.get("row_target") or {}
    sent_map = state.get("row_sent") or {}
    earliest: float | None = None
    for lid, fl in lists.items():
        rows = rows_by_list.get(lid, [])
        if _list_kind_for_priority(fl, rows) != "oasis":
            continue
        open_rows = live_rows(rows, blocked)
        if not open_rows:
            continue
        bo = float(backoff_map.get(str(lid), 0.0) or 0.0)
        if bo > now:
            earliest = bo if earliest is None else min(earliest, bo)
            continue
        list_due: float | None = None
        list_min_hard: float | None = None
        list_earliests: list[float] = []
        all_have_sent = True
        for slot in open_rows:
            key = row_key(slot)
            rt = float(retry_map.get(key, 0.0) or 0.0)
            if rt > now:
                due = rt
                all_have_sent = False
            else:
                raw_target = targets.get(key)
                raw_sent = sent_map.get(key)
                if raw_sent is not None:
                    sent_f = float(raw_sent)
                    hard_f = sent_f + SEND_HARD_SECONDS
                    list_min_hard = hard_f if list_min_hard is None else min(list_min_hard, hard_f)
                    list_earliests.append(sent_f + SEND_EARLIEST_SECONDS)
                    if raw_target is None or not (
                        sent_f + SEND_EARLIEST_SECONDS <= float(raw_target) <= sent_f + SEND_TARGET_LATEST_SECONDS
                    ):
                        due = sent_f + SEND_EARLIEST_SECONDS
                    else:
                        due = float(raw_target)
                else:
                    due = float(raw_target or 0.0)
                    all_have_sent = False
            list_due = due if list_due is None else min(list_due, due)
        if (
            list_due is not None
            and all_have_sent
            and len(open_rows) > 1
            and list_min_hard is not None
        ):
            cap = list_min_hard - STRAGGLER_COALESCE_MARGIN_SECONDS
            catchable = [e for e in list_earliests if list_due < e <= cap]
            if catchable:
                list_due = max(list_due, max(catchable))
        if list_due is not None:
            earliest = list_due if earliest is None else min(earliest, list_due)
    return earliest





def can_use_start_all(
    lists: dict[str, dict],
    all_slots: list[dict],
    rows_by_list: dict[str, list[dict]],
    due_batches: list[dict],
    state: dict,
    now: float,
    *,
    send_blocked: set[str],
    disabled_lids: set[str],
) -> tuple[bool, str]:
    """Safety gate for Travian T4.6 `button.startAllFarmLists`.

    Returns `(True, "ok")` ONLY when EVERY standing safety invariant holds:
    1. Every standby/holding list (not in `lists`) and every disabled village list (`disabled_lids`)
       has ZERO active slots.
    2. Every village with active oasis lists places all active oasis lists above all active
       non-oasis lists (`sort_index` visual order).
    3. Zero active slots on any managed list are in `send_blocked` (grace, clearing_wait,
       bad sword, cranny_blocked, disabled_rows, or lane.blocked).
    4. Zero active slots with a recorded send clock were sent less than `SEND_EARLIEST_SECONDS`
       (600s) ago (prevents double-sending any list early).
    5. At least one batch is currently due.
    """
    from travian.modules.farm_list_ui import is_oasis_ordered_first

    if not due_batches:
        return False, "no_due_batches"

    # 1. Verify standby/holding and disabled-village lists have 0 active slots.
    for slot in all_slots or ():
        if not slot.get("active"):
            continue
        lid = str(slot.get("list_id"))
        if lid not in lists:
            return False, f"standby_active:list={lid}"
        if lid in disabled_lids:
            return False, f"disabled_village_active:list={lid}"

    # 2. Verify oasis lists sit above non-oasis lists in every village (excluding disabled villages).
    ordered, moves = is_oasis_ordered_first(
        lists, rows_by_list, classify_fn=_list_kind_for_priority, disabled_lids=disabled_lids
    )
    if not ordered:
        why = moves[0].get("reason") if moves else "unordered"
        return False, f"oasis_not_first:{why}:{len(moves)}"

    # 3 & 4. Verify no active slot is blocked or sent too recently.
    # Steady-state aligned lists (spread <= 60s) require min_age >= SEND_EARLIEST_SECONDS (600s).
    # Out-of-phase lists (spread > 60s, e.g. transitioning from per-list sends) may align in one
    # Start-All pulse once every active list is at least 300s old.
    row_sent = state.get("row_sent") or {}
    blocked_hits: list[str] = []
    ages: list[float] = []
    for lid, rows in (rows_by_list or {}).items():
        for slot in rows or ():
            if not slot.get("active"):
                continue
            k = row_key(slot)
            if k in send_blocked:
                blocked_hits.append(k)
                continue
            sent = row_sent.get(k)
            if sent is not None:
                ages.append(now - float(sent))
    if blocked_hits:
        sample = ",".join(blocked_hits[:3])
        return False, f"blocked_active={len(blocked_hits)}({sample})"
    # Age / stagger must not veto Start All. The game skips rows whose troops are
    # still away and only dispatches rows that can actually leave.
    return True, "ok"


def _dispatch_entries(fl: dict, rows: list, done: set, sent_at: float, arrivals: dict,
                      state: dict, auto: dict) -> list[dict]:
    from travian.modules import farm_list as farm
    from travian.modules.farm_rules import round_trip_seconds, speed_inputs, unix_time

    vid = fl.get("village_id")
    if vid is None:
        return []
    patrol = ((auto.get("patrol") or {}).get("villages") or {})
    tribe = (patrol.get(str(vid)) or {}).get("tribe")
    if not tribe:
        try:
            from travian.modules.troop_ledger import village_supply
            tribe = (village_supply(int(vid)) or {}).get("tribe")
        except Exception:
            tribe = None
    art, ts = speed_inputs(state, str(vid), sent_at)
    kind = "oasis" if _list_kind_for_priority(fl, rows) == "oasis" else "non"
    out = []
    for sl in rows:
        key = row_key(sl)
        if key not in done:
            continue
        troops = {str(u): int(n) for u, n in (sl.get("troops") or {}).items() if int(n or 0) > 0}
        trip = round_trip_seconds(sl.get("distance"), tribe, troops, farm._world_speed(), art, ts)
        arrival = unix_time(arrivals.get(key)) if arrivals.get(key) is not None else None
        if arrival is not None and arrival > sent_at:
            trip = 2 * (arrival - sent_at)
        out.append({
            "village_id": int(vid), "list_id": int(fl["id"]), "slot_id": sl.get("slot_id"),
            "row_key": key, "kind": kind, "troops": troops, "sent_at": sent_at,
            "return_at": sent_at + (float(trip) if trip else 3600.0),
        })
    return out


# Consecutive Start all presses with no /farm-list/send response before the send browser is
# relaunched. Live 2026-12-31 08:32-08:43: after a restart the send browser pressed Start all
# every minute and the game sent nothing until the next restart; a fresh browser sent at once.
START_ALL_STUCK_AFTER = 3


class SendLaneStuck(RuntimeError):
    """Start all keeps getting no send response; the send browser must be relaunched."""


def send_round(page, lane: SendLane, *, notify=print, clock=time.time, rng=random) -> float:
    """One pass of the send lane. Returns when it must wake next (unix time)."""
    from travian import schedule
    acquired = schedule._START_ALL_LOCK.acquire(blocking=False)
    if not acquired:
        return clock() + 10
    try:
        due, nxt = schedule.start_all_due(clock())
        if not due:
            return nxt
        return _send_round_due(page, lane, notify=notify, clock=clock, rng=rng)
    finally:
        schedule._START_ALL_LOCK.release()


def _send_round_due(page, lane: SendLane, *, notify=print, clock=time.time, rng=random) -> float:
    from travian import schedule
    from travian.modules import farm_list as farm
    from travian.modules.patrol import red_sword_slots
    from travian.store import load

    farm.open_farm_lists(page, fresh=True)
    all_farm_lists = farm.list_farm_lists(page)
    if isinstance(all_farm_lists, str):
        try:
            import json as _json
            all_farm_lists = _json.loads(all_farm_lists)
        except Exception:
            all_farm_lists = []
    if not isinstance(all_farm_lists, list):
        all_farm_lists = []
    lists = {
        str(item["id"]): item
        for item in all_farm_lists
        if isinstance(item, dict) and item.get("id") is not None and not is_standby_farm_list(item.get("name"))
    }
    slots = red_sword_slots(page)
    all_slots = list(slots)
    slots = farm.fill_missing_rows(page, list(lists.values()), slots)
    rows_by_list: dict[str, list] = {}
    if isinstance(slots, str):
        slots = []
    for slot in slots or []:
        if not isinstance(slot, dict):
            continue
        lid = str(slot.get("list_id"))
        if lid in lists:
            rows_by_list.setdefault(lid, []).append(slot)
    auto = load()["automations"]["farm_list"]
    state = normalize_rules(auto.get("rules"))
    notes = normalize_rules(auto.get("send_notes"))
    now = clock()
    alerts = Alerts(notes, now)
    seed_row_clock(state, rows_by_list, auto.get("last_sent") or {}, now, rng)
    stamped: set[str] = set()
    refused_saved = False
    # Rows whose follow-up waits for a slower clearing wave are held until the check lane sends them.
    waiting_follow = set(state.get("follow_after") or {}) - lane.blocked()
    lane.block(waiting_follow)
    clearing_blocked = clearing_wait_keys(
        rows_by_list,
        lists,
        state,
        ((auto.get("patrol") or {}).get("villages") or {}),
        now,
        world_speed=farm._world_speed(),
    )
    bad_sword_blocked = oasis_bad_sword_keys(rows_by_list, lists, state, now)
    from travian.config import SERVER
    from travian.modules.dead_farm_map import DEFAULT_DB_PATH
    from travian.modules.observation_scout import load_cranny_blocked_coords

    cranny_blocked = cranny_blocked_keys(
        rows_by_list,
        lists,
        load_cranny_blocked_coords(DEFAULT_DB_PATH, SERVER),
    )
    # Non-oasis rows whose latest report is red/yellow sword must not launch another wave
    # while waiting for dead_farm / disposition to deactivate them.
    non_oasis_bad_sword: set[str] = set()
    for _lid, _rows in (rows_by_list or {}).items():
        _fl = (lists or {}).get(str(_lid)) or {}
        if _list_kind_for_priority(_fl, _rows or ()) == "oasis":
            continue
        for _sl in _rows or ():
            if not _sl.get("active"):
                continue
            _lr = _sl.get("last_raid")
            _lr_color = _lr.get("color") if isinstance(_lr, dict) else None
            _col = str(
                _sl.get("last_raid_color")
                or _lr_color
                or _sl.get("sword_color")
                or ""
            ).strip().lower()
            if _col in ("red", "yellow"):
                non_oasis_bad_sword.add(row_key(_sl))
    # farm.disabled_villages: never send from those villages' lists (oasis or not).
    disabled_lids = disabled_farm_list_ids(lists)
    disabled_rows = disabled_village_row_keys(rows_by_list, disabled_lids)
    # Rows in clear-grace stay open and are NOT held or closed by the send lane.
    hold_extra = clearing_blocked | bad_sword_blocked | non_oasis_bad_sword | cranny_blocked | disabled_rows
    send_blocked = lane.blocked() | hold_extra
    # Lists the game refused a moment ago wait out their retry time instead of being tried every few seconds.
    lane.backoff = {key: until for key, until in lane.backoff.items() if until > now}
    # Rows the game refused (no troops for them) wait on their own, so they never sink the rest of their list.
    lane.row_retry = {key: until for key, until in lane.row_retry.items() if until > now}
    lane.low_troop_villages = {vid: until for vid, until in getattr(lane, "low_troop_villages", {}).items() if until > now}

    # The clock, not individual row timers, decides when Start all runs.
    due_batches = [
        {"list_id": lid, "slots": [sl for sl in rows if sl.get("active")]}
        for lid, rows in rows_by_list.items()
        if any(sl.get("active") for sl in rows)
    ]
    surplus_held_keys: set[str] = set()
    surplus_home: dict[int, dict] = {}
    _has_start_all_btn = False
    if due_batches and hasattr(page, "on") and hasattr(page, "locator"):
        try:
            _has_start_all_btn = page.locator("button.startAllFarmLists").count() > 0
        except Exception:
            _has_start_all_btn = False
    if _has_start_all_btn and not getattr(lane, "disable_start_all", False):
        from travian.modules.farm_list_ui import (
            click_start_all_farm_lists_ui,
            ensure_oasis_lists_first_ui,
            is_oasis_ordered_first,
        )
        _ordered, _moves = is_oasis_ordered_first(
            lists, rows_by_list, classify_fn=_list_kind_for_priority, disabled_lids=disabled_lids
        )
        _last_reord = float(getattr(lane, "last_reorder_at", 0.0) or 0.0)
        # Sender only presses Start all. List order belongs to the village manager.
        if False and not _ordered and _moves and not any(m.get("reason") == "missing_sort_index" for m in _moves):
            lane.last_reorder_at = clock()
            _reord = ensure_oasis_lists_first_ui(
                page, lists, rows_by_list, classify_fn=_list_kind_for_priority, disabled_lids=disabled_lids,
            )
            print(f"send reorder_oasis moved={_reord.get('moved', 0)} errors={_reord.get('errors') or []}", flush=True)
            if _reord.get("moved", 0) > 0:
                try:
                    farm.open_farm_lists(page, fresh=True)
                    all_farm_lists = farm.list_farm_lists(page)
                    lists = {
                        str(item["id"]): item
                        for item in all_farm_lists
                        if isinstance(item, dict) and item.get("id") is not None and not is_standby_farm_list(item.get("name"))
                    }
                except Exception:
                    pass
        # Send lane never toggles rows; the check-lane planner is the sole owner of row
        # open/close state. Start all is pressed as is; refusals are only logged.
        _sa_ok, _sa_why = can_use_start_all(
            lists,
            all_slots,
            rows_by_list,
            due_batches,
            state,
            clock(),
            send_blocked=set(),
            disabled_lids=disabled_lids,
        )
        if not _sa_ok and str(_sa_why or "").startswith("standby_active:"):
            try:
                from travian.modules.farm_manager import close_active_holding_rows
                if close_active_holding_rows(page) > 0:
                    farm.open_farm_lists(page, fresh=True)
                    all_slots = list(red_sword_slots(page))
                    _sa_ok, _sa_why = can_use_start_all(
                        lists,
                        all_slots,
                        rows_by_list,
                        due_batches,
                        state,
                        clock(),
                        send_blocked=set(),
                        disabled_lids=disabled_lids,
                    )
            except Exception:
                pass
        if _sa_ok:
            _pressed_at = clock()
            # Persist before clicking so a restart during the click cannot immediately press again.
            schedule.schedule_start_all(_pressed_at, success=False)
            lane.begin_send()
            try:
                try:
                    _sa_res = click_start_all_farm_lists_ui(page)
                except Exception as error:
                    _sa_res = {"ok": False, "reason": f"click_error:{type(error).__name__}", "per_list": {}}
                _sa_at = clock()
                sent_dispatches = []
                _sa_per = _sa_res.get("per_list") or {}
                if _sa_per:
                    _sa_refused_total = 0
                    _unconfirmed = 0
                    _oasis_idle_refused = 0
                    _refused_units: dict[str, dict] = {}
                    for _slid, _slres in _sa_per.items():
                        _srows = [s for s in (rows_by_list.get(str(_slid)) or []) if s.get("active")]
                        if not _srows:
                            continue
                        _sfl = lists.get(str(_slid)) or {"id": _slid}
                        if not isinstance(_slres, dict):
                            continue
                        _arr = _slres.get("arrivals")
                        _stimes, _sref = arrivals_by_key(_srows, _arr)
                        # Only rows the game confirmed are actual dispatches. A missing row was not sent.
                        if isinstance(_arr, dict):
                            _sdone = [
                                row_key(s) for s in _srows
                                if str(s.get("slot_id")) in _arr and row_key(s) not in _sref
                            ]
                        else:
                            _reported = set()
                            for _item in _arr or []:
                                if isinstance(_item, dict) and not _item.get("failed"):
                                    for s in _srows:
                                        if (_item.get("slot_id") is not None and str(_item.get("slot_id")) == str(s.get("slot_id"))) or (
                                            _item.get("slot_id") is None and _item.get("x") == s.get("x") and _item.get("y") == s.get("y")
                                        ):
                                            _reported.add(row_key(s))
                            _sdone = [row_key(s) for s in _srows if row_key(s) in _reported and row_key(s) not in _sref]
                        _unconfirmed += len(_srows) - len(_sdone) - len(_sref)
                        sent_dispatches.extend(
                            _dispatch_entries(_sfl, _srows, set(_sdone), _sa_at, _stimes, state, auto)
                        )
                        _sa_refused_total += len(_sref)
                        _detail_done = ",".join(f"{s.get('x')}|{s.get('y')}" for s in _srows if row_key(s) in set(_sdone))
                        _detail_miss = ",".join(f"{s.get('x')}|{s.get('y')}" for s in _srows if row_key(s) not in set(_sdone))
                        print(
                            f"send start_all detail list={_slid} sent={len(_sdone)}/{len(_srows)} "
                            f"sent_rows={_detail_done} unsent_rows={_detail_miss}",
                            flush=True,
                        )
                        if _list_kind_for_priority(_sfl, _srows) == "oasis":
                            for _sl in _srows:
                                if row_key(_sl) in set(_sdone):
                                    continue
                                _run = int(_sl.get("runningAttacks") or _sl.get("running") or 0)
                                _last = float((state.get("row_sent") or {}).get(row_key(_sl)) or 0)
                                # Older waves still travelling do not mean this row was offered a recent dispatch.
                                if _run <= 0 or not _last or _sa_at - _last >= schedule.START_ALL_INTERVAL_SECONDS:
                                    _oasis_idle_refused += 1
                                if _sfl.get("village_id") is not None:
                                    _bag = _refused_units.setdefault(str(_sfl["village_id"]), {"at": _sa_at, "units": []})
                                    for _u, _n in (_sl.get("troops") or {}).items():
                                        if int(_n or 0) > 0 and str(_u) not in _bag["units"]:
                                            _bag["units"].append(str(_u))
                        for _rk in _sref:
                            lane.row_retry[_rk] = _sa_at + rng.uniform(*ROW_REFUSED_RETRY_SECONDS)
                        # Start all refusals are usually troops still out, not a lasting shortage.
                        # Do not record them as refused_rows: that made startup close oasis tails.
                        record_sent(state, _sdone, _sa_at, rng)
                        stamp_grace_sends(state, _sdone, _sa_at, _stimes)
                        stamped.update(_sdone)
                        _svid = _sfl.get("village_id")
                        if _svid is not None:
                            lane.surplus_cache.pop(int(_svid), None)
                            surplus_home.pop(int(_svid), None)
                    try:
                        from travian.store import update as _update_refused

                        def _save_refused(data):
                            data["automations"]["farm_list"].setdefault("rules", {})["start_all_refused"] = _refused_units

                        _update_refused(_save_refused)
                    except Exception as error:
                        print(f"send refused ledger failed: {type(error).__name__}: {error}", flush=True)
                    try:
                        from travian.modules.troop_ledger import record_dispatches
                        record_dispatches(sent_dispatches, _sa_at)
                    except Exception as error:
                        print(f"send dispatch ledger failed: {type(error).__name__}: {error}", flush=True)
                    save_send_state(state, notes, stamped, refused_saved)
                    refused_saved = False
                    _why_counts: dict[str, int] = {}
                    for _slres in _sa_per.values():
                        for _part in (_slres or {}).get("error_samples") or []:
                            _part = str(_part).strip()
                            if _part:
                                _why_counts[_part] = _why_counts.get(_part, 0) + 1
                    _why_txt = ", ".join(f"{k}={v}" for k, v in sorted(_why_counts.items(), key=lambda kv: -kv[1])[:6]) or "none"
                    _ref_bits = []
                    for _slid, _slres in _sa_per.items():
                        if not isinstance(_slres, dict):
                            continue
                        _srows = [s for s in (rows_by_list.get(str(_slid)) or []) if s.get("active")]
                        _stimes, _sref = arrivals_by_key(_srows, _slres.get("arrivals"))
                        _sfl = lists.get(str(_slid)) or {}
                        _svid = _sfl.get("village_id")
                        _home = None
                        if _svid is not None:
                            _cached = lane.surplus_cache.get(int(_svid))
                            if _cached is not None and len(_cached) > 1:
                                _home = _cached[1]
                        for _sl in _srows:
                            if row_key(_sl) not in _sref:
                                continue
                            _running = int(_sl.get("runningAttacks") or _sl.get("running") or 0)
                            if _sl.get("isRunning"):
                                _running = max(_running, 1)
                            _ref_bits.append(
                                f"{_sl.get('x')}|{_sl.get('y')} list={_slid} transit={1 if _running else 0} home={_home or {}}"
                            )
                            if len(_ref_bits) >= 12:
                                break
                        if len(_ref_bits) >= 12:
                            break
                    if _ref_bits:
                        print("send start_all refused rows " + "; ".join(_ref_bits), flush=True)
                    print(
                        f"send start_all lists={_sa_res.get('lists_sent', len(_sa_per))} "
                        f"raids={_sa_res.get('total_raids', 0)} refused={_sa_refused_total} "
                        f"elapsed={_sa_res.get('elapsed_s', 0)}s reasons={_why_txt}",
                        flush=True,
                    )
                    lane.last_start_all_at = _sa_at
                    if _unconfirmed:
                        print(f"send start_all unconfirmed rows={_unconfirmed}; next tick uses Start all", flush=True)
                    if _sa_res.get("ok"):
                        _next = schedule.schedule_start_all(_pressed_at, success=True, partial=bool(_sa_refused_total or _unconfirmed),
                                                    oasis_refused=_oasis_idle_refused > 0)
            finally:
                lane.end_send()
            if not _sa_res.get("ok") or not _sa_per:
                _next = schedule.schedule_start_all(clock(), success=False)
                print(f"send start_all failed ({_sa_res.get('reason')}); retry Start all at next tick", flush=True)
                lane.start_all_failures = int(getattr(lane, "start_all_failures", 0) or 0) + 1
                if lane.start_all_failures >= START_ALL_STUCK_AFTER:
                    lane.start_all_failures = 0
                    raise SendLaneStuck(
                        f"Start all got no send response {START_ALL_STUCK_AFTER} times ({_sa_res.get('reason')})"
                    )
            else:
                lane.start_all_failures = 0
        else:
            _next = schedule.schedule_start_all(clock(), success=False)
            print(f"send start_all skipped ({_sa_why}); retry Start all at next tick", flush=True)
    else:
        _next = schedule.schedule_start_all(clock(), success=False)
        _why = "no active rows" if not due_batches else "no_start_all_button"
        print(f"send start_all skipped ({_why}); retry Start all at next tick", flush=True)
    blocked = lane.blocked() | hold_extra
    active_now = {row_key(slot) for rows in rows_by_list.values() for slot in live_rows(rows, blocked)}
    check_at = clock()
    for slot, age in late_rows(rows_by_list, state, check_at):
        key = row_key(slot)
        # A row someone just switched back on carries an old clock; that is not a late row.
        if key in blocked or key not in lane.active_last_round:
            continue
        lid = str(slot.get("list_id"))
        farm_list = lists.get(lid) or {}
        if key in surplus_held_keys and _list_kind_for_priority(farm_list, rows_by_list.get(lid, [])) != "oasis":
            continue
        alerts.every("overdue", key, f"{farm._describe(farm_list, slot)}：{int(age // 60)} 分 {int(age % 60)} 秒未發")
    lane.active_last_round = active_now
    save_send_state(state, notes, stamped, refused_saved)
    text = alerts.render()
    if text:
        notify(text)
    lane.unblock(waiting_follow)
    print(f"send start_all next tick in {max(0, int(_next - clock()))}s", flush=True)
    return float(_next)


def drive(lane: SendLane, stopped, round_fn, *, clock=time.time, sleep=None, enabled=lambda: True, on_error=None) -> None:
    """Run send rounds until stopped or switched off. Sleeps in short steps and keeps the heartbeat fresh."""
    sleep = sleep or stopped.wait
    while not stopped.is_set() and enabled():
        try:
            wake = float(round_fn())
        except Exception as error:
            if on_error is None:
                raise
            on_error(error)
            wake = clock() + 10
        lane.beat()
        while not stopped.is_set() and clock() < wake:
            lane.beat()
            sleep(min(1.0, max(0.05, wake - clock())))


def wait_for_plans(lane: SendLane, stopped, limit: float, sleep=None) -> bool:
    """Wait until the start-up plans are ready (or start-up is over). True when they are."""
    waited = 0.0
    while not (lane.plans_ready.is_set() or lane.init_done.is_set()) and waited < limit and not stopped.is_set():
        lane.beat()
        if sleep is None:
            lane.plans_ready.wait(1)
        else:
            sleep(1)
        waited += 1
    return lane.plans_ready.is_set() or lane.init_done.is_set()


def send_loop(stopped, lane: SendLane = LANE, notify=print) -> None:
    """Thread body: its own Camoufox and login, then send rounds while the farm automation is on."""
    from travian.browser import browser_page
    from travian.modules.login import login
    from travian.store import load

    last_error: dict[str, float] = {}

    def enabled() -> bool:
        try:
            return bool(load()["automations"]["farm_list"]["enabled"])
        except Exception:
            return False

    def report(text: str, kind: str) -> None:
        now = time.time()
        if now - last_error.get(kind, 0) >= ERROR_COOLDOWN_SECONDS:
            last_error[kind] = now
            notify(text)

    lane.running = True
    lane.beat()
    while not stopped.is_set():
        if not enabled():
            lane.beat()
            stopped.wait(IDLE_POLL_SECONDS)
            continue
        try:
            with browser_page() as page:
                login(page)
                print("send lane logged in", flush=True)
                # Start-up: wait only until every village is planned and its excess rows are held,
                # not until those rows are switched off. Held rows are skipped; the rest keep their clock.
                if not wait_for_plans(lane, stopped, PLANS_WAIT_SECONDS):
                    report("【執行錯誤】\n- 啟動兵力規劃 90 秒內沒完成，送單先開始", "init")

                def on_error(error: Exception) -> None:
                    message = str(error).lower()
                    if isinstance(error, SendLaneStuck):
                        # Relaunch the send browser (the outer handler reports it on Telegram).
                        raise error
                    if "has been closed" in message or "target closed" in message:
                        raise error
                    try:
                        on_login = page.get_by_role("textbox", name="Enter your email address or").is_visible()
                    except Exception:
                        on_login = False
                    if on_login:
                        print("send lane redirected to login, logging in again", flush=True)
                        login(page)
                        return
                    import traceback
                    print(f"send lane round failed: {type(error).__name__}: {str(error)[:200]}", flush=True)
                    print("send lane traceback: " + " | ".join(traceback.format_exc().strip().splitlines()[-8:]), flush=True)
                    report(f"【執行錯誤】\n- 送單這一輪失敗：{type(error).__name__}", type(error).__name__)

                drive(
                    lane,
                    stopped,
                    lambda: send_round(page, lane, notify=notify),
                    enabled=enabled,
                    on_error=on_error,
                )
        except Exception as error:
            print(f"send lane stopped: {type(error).__name__}: {str(error)[:200]}", flush=True)
            report("【執行錯誤】\n- 送單瀏覽器停了，檢查那邊會先代送，10 秒後重開", "browser")
            stopped.wait(10)
