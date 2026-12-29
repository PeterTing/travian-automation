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
    """Send only these rows of one list.

    Ticks exactly these rows, presses the list's start button and lets the request
    out only when it names this list and these rows (or the whole list, when
    allow_whole_list says that is the same thing). The ticks are put back after.
    """
    from travian.modules import farm_list as farm

    global _SHAPE_LOGGED
    wanted = sorted({str(item) for item in slot_ids})
    if not wanted:
        return {"ok": False, "reason": "no rows"}
    if not farm._ensure_farm_list_expanded(page, int(list_id)):
        return {"ok": False, "reason": "list not expanded"}
    picked = _select_only(page, int(list_id), wanted)
    try:
        if picked.get("missing"):
            return {"ok": False, "reason": f"row missing {picked['missing'][:3]}"}
        if sorted(picked.get("checked") or []) != wanted:
            return {"ok": False, "reason": "row ticks did not take"}
        button = farm._farm_list_wrapper(page, int(list_id)).locator(".farmListHeader button.startFarmList")
        if button.count() == 0:
            return {"ok": False, "reason": "start button missing"}
        try:
            def _btn_disabled() -> bool:
                return bool(
                    farm._is_disabled(button.first)
                    or (hasattr(button.first, "is_disabled") and button.first.is_disabled())
                )

            if _btn_disabled():
                for _ in range(12):
                    if hasattr(page, "wait_for_timeout"):
                        page.wait_for_timeout(150)
                    if not _btn_disabled():
                        break
            if _btn_disabled():
                return {"ok": False, "reason": "start button disabled"}
        except Exception:
            pass
        verdict: dict = {}

        def guard(route, request) -> None:
            try:
                body = request.post_data_json
            except Exception:
                body = None
            result = check_send_body(body, list_id, wanted, allow_whole_list=allow_whole_list)
            result["shape"] = body_shape(body)
            verdict.update(result)
            if result["ok"]:
                route.continue_()
            else:
                route.abort()

        page.route(SEND_API, guard)
        try:
            try:
                button.first.scroll_into_view_if_needed(timeout=2_000)
            except Exception:
                pass
            click_timeout_ms = min(1_500, max(500, int(timeout_ms) // 3))
            with page.expect_request(SEND_API, timeout=timeout_ms) as asked:
                try:
                    button.first.click(timeout=click_timeout_ms, force=True)
                except Exception:
                    button.first.evaluate("node => node.click()")
            request = asked.value
            for _ in range(30):
                if verdict:
                    break
                page.wait_for_timeout(100)
            if not _SHAPE_LOGGED:
                _SHAPE_LOGGED = True
                print(f"farm send body {verdict.get('shape')} verdict={verdict.get('ok')} why={verdict.get('why')}", flush=True)
            if not verdict.get("ok"):
                return {"ok": False, "reason": f"guard: {verdict.get('why') or 'no verdict'}", "whole": bool(verdict.get("whole"))}
            response = request.response()
            if response is None:
                return {"ok": False, "reason": "no response"}
            sent = farm._raids_from_send(response.json())
        finally:
            try:
                page.unroute(SEND_API, guard)
            except Exception:
                pass
        sent["ok"] = sent.get("raids_sent", 0) > 0
        sent["rows"] = wanted
        sent["whole"] = bool(verdict.get("whole"))
        return sent
    finally:
        try:
            _select_only(page, int(list_id), list(picked.get("before") or []))
        except Exception:
            pass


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
    *,
    closed_updates: dict | None = None,
    ownership_updates: dict | None = None,
    notified_updates: dict | None = None,
) -> None:
    """Write this lane's part only: row clocks (the later send wins), grace clocks, and pre-send oasis guards."""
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
        if "start_all_holds" in state:
            current["start_all_holds"] = dict(state.get("start_all_holds") or {})
        if refused:
            marks = dict(current.get("refused_rows") or {})
            marks.update(state.get("refused_rows") or {})
            current["refused_rows"] = marks
        if closed_updates:
            closed = dict(current.get("closed") or {})
            closed.update(closed_updates)
            current["closed"] = closed
        if ownership_updates:
            ownership = dict(current.get("ownership") or {})
            ownership.update(ownership_updates)
            current["ownership"] = ownership
        if notified_updates:
            notified = dict(current.get("notified") or {})
            notified.update(notified_updates)
            current["notified"] = notified
        auto["rules"] = current
        auto["send_notes"] = {name: notes[name] for name in ("notified", "alerted", "pending_alerts")}

    update(mutate)


def _guard_fragile_oasis_rows(
    page,
    farm,
    farm_list: dict,
    rows: list,
    *,
    state: dict,
    notes: dict,
    alerts: Alerts,
    patrol_villages: dict,
    now: float,
    clock,
    lane: SendLane,
    stamped: set[str],
    hold_extra: set[str],
) -> list:
    """Check live animals before sending fragile active oasis waves so respawned beasts are skipped."""
    if not rows or not hasattr(page, "goto"):
        return rows
    from travian.modules import oasis_combat

    vid = farm_list.get("village_id")
    vkey = str(vid or "")
    tribe = (patrol_villages.get(vkey) or {}).get("tribe")
    if tribe is None:
        return rows
    s_levels = smithy_inputs(state, vkey, now)
    list_id = str(farm_list.get("id") or "")
    name = farm_list.get("name") or list_id
    fragile = [
        slot for slot in rows
        if slot.get("x") is not None and slot.get("y") is not None
        and oasis_combat.oasis_wave_is_fragile(tribe, slot.get("troops"), smithy_levels=s_levels)
    ]
    if not fragile:
        return rows
    kept = []
    fragile_keys = {row_key(slot) for slot in fragile}
    to_close: list[tuple[dict, str, dict]] = []
    left_page = False
    for slot in rows:
        key = row_key(slot)
        if key not in fragile_keys:
            kept.append(slot)
            continue
        try:
            info = oasis_combat.read_oasis_animals(page, int(slot["x"]), int(slot["y"])) or {}
        except Exception as error:
            info = {"status": "unreadable", "reason": type(error).__name__, "animals": {}}
        left_page = True
        status = info.get("status") or "unreadable"
        if status == "occupied":
            to_close.append((slot, "ownership", {}))
            hold_extra.add(key)
            continue
        if status != "ok":
            hold_extra.add(key)
            lane.row_retry[key] = clock() + OASIS_PRECHECK_RETRY_SECONDS
            print(
                f"send {name} oasis check_retry {slot['x']}|{slot['y']} "
                f"status={status} reason={info.get('reason')}",
                flush=True,
            )
            continue
        animals = oasis_combat.normalize_animals(info.get("animals"))
        if animals:
            to_close.append((slot, "animals_live", animals))
            hold_extra.add(key)
            continue
        kept.append(slot)
    if left_page:
        farm.open_farm_lists(page, fresh=True)
    if to_close:
        closed_updates: dict = {}
        ownership_updates: dict = {}
        check_now = clock()
        for slot, reason, animals in to_close:
            key = row_key(slot)
            outcome = ""
            if slot.get("slot_id") is not None and list_id.isdigit():
                outcome = farm.deactivate_slot(page, int(list_id), slot["slot_id"])
            if outcome:
                slot["active"] = False
            else:
                lane.row_retry[key] = check_now + OASIS_PRECHECK_RETRY_SECONDS
            if reason == "ownership":
                ownership_updates[key] = check_now
                state.setdefault("ownership", {})[key] = check_now
                alerts.once("ownership", key, f"{farm._describe(farm_list, slot)}（送單前發現綠洲已被佔領，已停發）")
                print(
                    f"send {name} oasis occupied {slot['x']}|{slot['y']} -> {outcome or 'close_failed'}",
                    flush=True,
                )
            else:
                record = {"reason": "animals_live", "at": check_now, "animals": animals}
                closed_updates[key] = record
                state.setdefault("closed", {})[key] = record
                sig = oasis_combat.animals_signature(animals)
                animals_text = oasis_combat.format_animals_zh(animals)
                alerts.once("oasis_animals", f"{key}:{sig}", f"{farm._describe(farm_list, slot)}：{animals_text}")
                print(
                    f"send {name} oasis animals {slot['x']}|{slot['y']} animals={animals} -> {outcome or 'close_failed'}",
                    flush=True,
                )
        save_send_state(
            state,
            notes,
            stamped,
            False,
            closed_updates=closed_updates,
            ownership_updates=ownership_updates,
        )
    return kept



def _close_bad_sword_oasis_rows(
    page,
    farm,
    rows_by_list: dict,
    lists: dict,
    bad_sword_blocked: set[str],
    *,
    state: dict,
    notes: dict,
    alerts: Alerts,
    lane: SendLane,
    stamped: set[str],
    clock,
) -> None:
    """Deactivate active red/yellow oasis rows right away on the send lane.

    The check lane can be busy clearing dozens of oasis rows in another village; closing
    here keeps bad-sword oasis rows off in the game UI immediately and notifies once.
    """
    if not bad_sword_blocked or not hasattr(farm, "deactivate_slot"):
        return
    index: dict[str, tuple[str, dict, dict]] = {}
    for list_id, rows in (rows_by_list or {}).items():
        fl = (lists or {}).get(str(list_id)) or {"id": list_id}
        for slot in rows or ():
            index[row_key(slot)] = (str(list_id), fl, slot)
    closed_updates: dict = {}
    notified_updates: dict = {}
    check_now = clock()
    grace_map = state.get("grace") or {}
    for key in sorted(bad_sword_blocked):
        if key in lane.row_retry:
            continue
        item = index.get(key)
        if not item:
            continue
        list_id, farm_list, slot = item
        if not slot.get("active") or slot.get("slot_id") is None or not list_id.isdigit():
            continue
        col = slot_color(slot)
        if col not in ("red", "yellow"):
            continue
        grace = grace_map.get(key)
        if isinstance(grace, dict) and grace_status(slot, grace, check_now) == "waiting":
            continue
        name = farm_list.get("name") or list_id
        wave = outbound_clearing_wave(state, key, check_now)
        reason = "clearing_wait" if wave is not None else "sword"
        try:
            outcome = farm.deactivate_slot(page, int(list_id), slot["slot_id"])
        except Exception as error:
            outcome = ""
            print(
                f"send close_failed {reason} {name} {slot.get('x')}|{slot.get('y')} err={type(error).__name__}",
                flush=True,
            )
        if not outcome:
            lane.row_retry[key] = check_now + OASIS_PRECHECK_RETRY_SECONDS
            print(f"send close_failed {reason} {name} {slot.get('x')}|{slot.get('y')}", flush=True)
            continue
        slot["active"] = False
        record = {"reason": reason, "at": check_now, "color": col, "raid_at": slot.get("raid_at")}
        closed_updates[key] = record
        state.setdefault("closed", {})[key] = record
        if reason == "sword":
            kind = "oasis_yellow" if col == "yellow" else "oasis_red"
            if not sword_event_seen(state, kind, key, slot.get("raid_at")):
                note = "（本來就關著）" if outcome == "already" else ""
                alerts.once(kind, f"{key}:{slot.get('raid_at') or ''}", farm._describe(farm_list, slot, col) + note)
                before_notified = set((state.get("notified") or {}).keys())
                sword_event_mark(state, kind, key, slot.get("raid_at"), check_now)
                for nkey in set((state.get("notified") or {}).keys()) - before_notified:
                    notified_updates[nkey] = state["notified"][nkey]
        print(f"send close {reason} {name} {slot.get('x')}|{slot.get('y')} -> {outcome}", flush=True)
    if closed_updates or notified_updates:
        save_send_state(
            state,
            notes,
            stamped,
            False,
            closed_updates=closed_updates,
            notified_updates=notified_updates,
        )


OASIS_GUARD_SECONDS = 120.0

# Standby / holding lists are never sent: their rows are parked targets (under-surplus dead farms,
# pending scouts, failed scouts). Travian creates newly added rows ACTIVE, so a standby row can be
# active in the UI; the send lane must still never raid from these lists.
_STANDBY_EXACT = {"auto-dead-failed", "auto-dead-pending"}
_STANDBY_MARKERS = ("waiting", "standby", "parked")


def is_standby_farm_list(name) -> bool:
    low = str(name or "").strip().lower()
    if str(name or "").strip() in ("觀察", "山洞大於倉庫"):
        # Observation and cranny>warehouse holding lists are never sent.
        return True
    if low in _STANDBY_EXACT:
        return True
    return low.startswith("auto-dead-") and any(m in low for m in _STANDBY_MARKERS)


def _list_kind_for_priority(farm_list: dict, rows: list) -> str:
    name = str(farm_list.get("name") or "").strip().lower()
    if name.startswith("auto-dead-"):
        return "auto_dead"
    if "oasis" in name or classify_list(rows)[0] == "oasis":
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




def sync_start_all_holds(
    page,
    lists: dict,
    all_slots: list,
    rows_by_list: dict,
    state: dict,
    *,
    send_blocked: set[str],
    disabled_lids: set[str],
    surplus_held: set[str],
    limit: int = 220,
) -> dict:
    """Make "active" mean "should be sent" so Start All can be pressed.

    Rows that must not go out (grace, held, standby, disabled village, surplus
    reserve, waiting demolition) are switched off and remembered. When the hold
    ends, only those remembered rows are switched back on.
    """
    from travian.modules import farm_list as farm

    holds = dict(state.get("start_all_holds") or {})
    must_off = set(send_blocked) | set(surplus_held)
    changed = {"off": 0, "on": 0, "failed": 0}
    budget = limit

    def _toggle(slot, lid, turn_on: bool) -> bool:
        sid = slot.get("slot_id")
        if sid is None or not str(lid).isdigit():
            print(f"send start_all hold toggle failed {lid} {slot.get('x')}|{slot.get('y')} slot=missing", flush=True)
            return False
        def _once() -> bool:
            if turn_on:
                return bool(farm.activate_slot(page, int(lid), sid))
            return bool(farm.deactivate_slot(page, int(lid), sid))
        try:
            if _once():
                return True
            # Long lists virtualize rows; bring the slot into the DOM and retry once.
            try:
                from travian.modules.farm_list_ui import scroll_slot_into_dom
                scroll_slot_into_dom(page, int(lid), sid)
            except Exception:
                pass
            if _once():
                return True
            why = getattr(farm, "LAST_CLOSE_FAIL", "") or "unknown"
            print(
                f"send start_all hold toggle failed {lid} {slot.get('x')}|{slot.get('y')} "
                f"slot={sid} on={turn_on} why={why}",
                flush=True,
            )
            return False
        except Exception as exc:
            print(f"send start_all hold toggle failed {lid} {slot.get('x')}|{slot.get('y')} {type(exc).__name__}", flush=True)
            return False

    # Standby / holding lists and disabled-village lists: active rows must be off.
    for slot in all_slots or ():
        if budget <= 0:
            break
        if not isinstance(slot, dict) or not slot.get("active"):
            continue
        lid = str(slot.get("list_id"))
        if lid in lists and lid not in disabled_lids:
            continue
        if _toggle(slot, lid, False):
            slot["active"] = False
            changed["off"] += 1
        else:
            changed["failed"] += 1
        budget -= 1

    for lid, rows in (rows_by_list or {}).items():
        for slot in rows or ():
            if budget <= 0:
                break
            if not isinstance(slot, dict):
                continue
            key = row_key(slot)
            blocked = key in must_off or str(lid) in disabled_lids
            if slot.get("active") and blocked:
                if _toggle(slot, lid, False):
                    slot["active"] = False
                    holds[key] = {"list_id": str(lid), "slot_id": slot.get("slot_id")}
                    changed["off"] += 1
                else:
                    changed["failed"] += 1
                budget -= 1
            elif (not slot.get("active")) and key in holds and not blocked:
                if _toggle(slot, lid, True):
                    slot["active"] = True
                    holds.pop(key, None)
                    changed["on"] += 1
                else:
                    changed["failed"] += 1
                budget -= 1
            elif slot.get("active") and key in holds and not blocked:
                holds.pop(key, None)

    state["start_all_holds"] = holds
    if changed["off"] or changed["on"] or changed["failed"]:
        print(
            f"send start_all holds off={changed['off']} on={changed['on']} failed={changed['failed']} remembered={len(holds)}",
            flush=True,
        )
    return changed



def start_all_rhythm_allows(
    lists: dict,
    rows_by_list: dict,
    state: dict,
    now: float,
    last_press_at: float | None,
) -> tuple[bool, str]:
    """Press Start all when the oasis cycle is due, or when enough rows are home.

    Do not use the old minimum-age veto that skipped Start all forever.
    A press about every 70 seconds re-asks rows whose troops are still out,
    and the game answers 村莊裡沒有足夠的軍隊.
    """
    cycle = 9 * 60
    if last_press_at is None:
        return True, "first_press"
    since = now - float(last_press_at)
    if since >= cycle:
        return True, f"oasis_cycle_due:{int(since)}s"
    active = 0
    idle = 0
    oasis_due = 0
    row_sent = state.get("row_sent") or {}
    for lid, rows in (rows_by_list or {}).items():
        kind = classify_list(rows_by_list.get(str(lid), []) or [])[0]
        for slot in rows or ():
            if not slot.get("active"):
                continue
            active += 1
            running = int(slot.get("runningAttacks") or slot.get("running") or 0)
            if slot.get("isRunning"):
                running = max(running, 1)
            if running <= 0:
                idle += 1
            if kind == "oasis":
                sent = row_sent.get(row_key(slot))
                if sent is None or now - float(sent) >= cycle:
                    oasis_due += 1
    need_idle = max(10, int(active * 0.15))
    if idle >= need_idle:
        return True, f"troops_home:{idle}/{active}"
    return False, f"rhythm_wait since={int(since)}s idle={idle}/{active} oasis_due={oasis_due}"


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

    # 2. Verify oasis lists sit above non-oasis lists in every village.
    ordered, moves = is_oasis_ordered_first(lists, rows_by_list, classify_fn=_list_kind_for_priority)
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


def send_round(page, lane: SendLane, *, notify=print, clock=time.time, rng=random) -> float:
    """One pass of the send lane. Returns when it must wake next (unix time)."""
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
    grace_blocked = grace_wait_keys(rows_by_list, state, now)
    bad_sword_blocked = oasis_bad_sword_keys(rows_by_list, lists, state, now)
    _close_bad_sword_oasis_rows(
        page,
        farm,
        rows_by_list,
        lists,
        bad_sword_blocked,
        state=state,
        notes=notes,
        alerts=alerts,
        lane=lane,
        stamped=stamped,
        clock=clock,
    )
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
    hold_extra = clearing_blocked | grace_blocked | bad_sword_blocked | non_oasis_bad_sword | cranny_blocked | disabled_rows
    send_blocked = lane.blocked() | hold_extra
    # Lists the game refused a moment ago wait out their retry time instead of being tried every few seconds.
    lane.backoff = {key: until for key, until in lane.backoff.items() if until > now}
    # Rows the game refused (no troops for them) wait on their own, so they never sink the rest of their list.
    lane.row_retry = {key: until for key, until in lane.row_retry.items() if until > now}
    lane.low_troop_villages = {vid: until for vid, until in getattr(lane, "low_troop_villages", {}).items() if until > now}

    def sendable_rows() -> dict:
        return {
            key: [slot for slot in rows if row_key(slot) not in lane.row_retry]
            for key, rows in rows_by_list.items()
            if key not in lane.backoff
        }

    sendable = sendable_rows()
    raw_due = schedule_sends(sendable, state, clock(), blocked=send_blocked)
    due_batches = prioritize_send_batches(
        raw_due,
        lists,
        rows_by_list,
        state,
        clock(),
        blocked=send_blocked,
        backoff=lane.backoff,
        row_retry=lane.row_retry,
    )
    # Track non-oasis rows intentionally held back for oasis protection (deferred by
    # guarded/due oasis or filtered out by oasis surplus reserve) so they don't spam
    # repetitive 11-minute overdue Telegram alerts.
    kept_keys = {row_key(sl) for b in due_batches for sl in b["slots"]}
    surplus_held_keys: set[str] = set()
    for b in raw_due:
        b_lid = str(b["list_id"])
        b_fl = lists.get(b_lid) or {"id": b_lid}
        if _list_kind_for_priority(b_fl, rows_by_list.get(b_lid, [])) != "oasis":
            for sl in b["slots"]:
                k = row_key(sl)
                if k not in kept_keys:
                    surplus_held_keys.add(k)
    surplus_home: dict[int, dict] = {}
    surplus_tribe: dict[int, int | None] = {}
    patrol_villages = ((auto.get("patrol") or {}).get("villages") or {})
    cfg_world_speed = float(((load().get("params") or {}).get("dead_farm") or {}).get("world_speed") or 1.0)
    kept_list_ids = {str(b["list_id"]) for b in due_batches}
    deferred_lists = [
        f"{(lists.get(str(b['list_id'])) or {}).get('name') or b['list_id']}#{b['list_id']}"
        for b in raw_due
        if str(b["list_id"]) not in kept_list_ids
    ]
    if deferred_lists:
        print(f"send deferred lists={deferred_lists} (same-village oasis due/backoff)", flush=True)
    preempt_wake: float | None = None
    # Fast Start-All path: when all safety invariants hold (oasis lists ordered first per village,
    # 0 active slots on disabled/holding lists, 0 blocked active rows, all active rows >= 10m since
    # last send), click Travian's native button.startAllFarmLists once instead of slow per-list clicks.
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
        _ordered, _moves = is_oasis_ordered_first(lists, rows_by_list, classify_fn=_list_kind_for_priority)
        _last_reord = float(getattr(lane, "last_reorder_at", 0.0) or 0.0)
        if not _ordered and _moves and not any(m.get("reason") == "missing_sort_index" for m in _moves):
            lane.last_reorder_at = clock()
            _reord = ensure_oasis_lists_first_ui(
                page, lists, rows_by_list, classify_fn=_list_kind_for_priority,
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
        sync_start_all_holds(
            page,
            lists,
            all_slots,
            rows_by_list,
            state,
            send_blocked=send_blocked,
            disabled_lids=disabled_lids,
            surplus_held=surplus_held_keys,
        )
        _sa_ok, _sa_why = can_use_start_all(
            lists,
            all_slots,
            rows_by_list,
            due_batches,
            state,
            clock(),
            send_blocked=send_blocked,
            disabled_lids=disabled_lids,
        )
        if _sa_ok:
            _rhythm_ok, _rhythm_why = start_all_rhythm_allows(
                lists,
                rows_by_list,
                state,
                clock(),
                getattr(lane, "last_start_all_at", None),
            )
            if not _rhythm_ok:
                _sa_ok = False
                _sa_why = _rhythm_why
        if _sa_ok:
            lane.begin_send()
            try:
                _sa_res = click_start_all_farm_lists_ui(page)
            finally:
                lane.end_send()
            _sa_at = clock()
            _sa_per = _sa_res.get("per_list") or {}
            if _sa_res.get("ok") and _sa_per:
                _sa_refused_total = 0
                for _slid, _slres in _sa_per.items():
                    _srows = [s for s in (rows_by_list.get(str(_slid)) or []) if s.get("active")]
                    if not _srows:
                        continue
                    _sfl = lists.get(str(_slid)) or {"id": _slid}
                    if not isinstance(_slres, dict):
                        continue
                    _arr = _slres.get("arrivals")
                    _stimes, _sref = arrivals_by_key(_srows, _arr)
                    _sdone = [row_key(s) for s in _srows if row_key(s) not in _sref]
                    _sa_refused_total += len(_sref)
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
                due_batches = []
            else:
                print(
                    f"send start_all failed ({_sa_res.get('reason')}); fallback per-list",
                    flush=True,
                )
        else:
            print(f"send start_all skipped ({_sa_why}); fallback per-list", flush=True)
    for idx, batch in enumerate(due_batches):
        list_id = batch["list_id"]
        farm_list = lists.get(list_id) or {"id": list_id}
        name = farm_list.get("name") or list_id
        rows = batch["slots"]
        batch_kind = _list_kind_for_priority(farm_list, rows_by_list.get(list_id, []))
        if batch_kind != "oasis":
            check_now = clock()
            next_oasis = _earliest_oasis_due(
                lists,
                rows_by_list,
                state,
                check_now,
                blocked=send_blocked,
                backoff=lane.backoff,
                row_retry=lane.row_retry,
            )
            _starved = False
            try:
                _dl = float(batch.get("deadline") or check_now)
                _starved = (check_now - _dl) >= 20 * 60
            except (TypeError, ValueError):
                _starved = False
            # Preempt only for an oasis that is actually about to send. An oasis
            # already overdue but not sent this round is waiting/backoff, and must
            # not block non-oasis lists. A non-oasis list overdue by 20+ minutes
            # is starved and gets this turn after oasis priority has already run.
            if (
                next_oasis is not None
                and next_oasis >= check_now - 1.0
                and check_now >= next_oasis - OASIS_PREEMPT_LEAD_SECONDS
                and not _starved
            ):
                preempt_wake = next_oasis
                print(
                    f"send preempted before {name} list={list_id} kind={batch_kind} "
                    f"oasis_due_in={next_oasis - check_now:.1f}s remaining={len(due_batches) - idx}",
                    flush=True,
                )
                break
        if batch.get("surplus_village") is None and batch_kind != "oasis":
            _bvid = farm_list.get("village_id")
            if _bvid is not None and int(_bvid) in lane.low_troop_villages:
                batch = dict(batch, surplus_village=int(_bvid))
        if batch.get("surplus_village") is not None:
            svid = int(batch["surplus_village"])
            if svid not in surplus_home:
                cached = lane.surplus_cache.get(svid)
                if cached is not None and (clock() - cached[0]) < SURPLUS_HOME_CACHE_SECONDS:
                    surplus_home[svid] = dict(cached[1])
                    surplus_tribe[svid] = cached[2]
                else:
                    try:
                        from travian.modules.patrol import _home_troops, learn_village
                        lane.yield_to_send() if hasattr(lane, "yield_to_send") else None
                        learned = learn_village(page, svid) or {}
                        surplus_home[svid] = (_home_troops(page) or {}) if learned.get("player") else {}
                        surplus_tribe[svid] = learned.get("tribe")
                        lane.surplus_cache[svid] = (clock(), dict(surplus_home[svid]), surplus_tribe[svid])
                    except Exception as error:
                        surplus_home[svid] = {}
                        surplus_tribe[svid] = None
                        print(f"send {name} surplus read failed {type(error).__name__}", flush=True)
                    farm.open_farm_lists(page, fresh=True)
            oasis_rows = [
                slot
                for lid, fl in lists.items()
                if fl.get("village_id") is not None and int(fl["village_id"]) == svid
                and _list_kind_for_priority(fl, rows_by_list.get(lid, [])) == "oasis"
                for slot in rows_by_list.get(lid, [])
            ]
            from travian.modules.farm_rules import speed_inputs as _speed_inputs
            v_total = (state.get("plan_total") or {}).get(str(svid))
            v_tribe = surplus_tribe.get(svid)
            if v_tribe is None:
                v_tribe = (patrol_villages.get(str(svid)) or {}).get("tribe")
            v_art, v_ts = _speed_inputs(state, str(svid), now)
            v_pending = int((state.get("open_pending") or {}).get(str(svid)) or 0)
            # Ordinary manual lists only yield to the next oasis batch (home minus burst).
            # The steady-demand cap on total owned can be 0 permanently on villages whose
            # oasis steady need exceeds owned t5/t6 (live 09-3C fat rows=0/1 since 12-20).
            reserve_steady = _list_kind_for_priority(farm_list, rows_by_list.get(list_id, [])) != "normal"
            fit = surplus_rows_for_auto_dead(
                rows,
                surplus_home[svid],
                oasis_rows,
                tribe=v_tribe,
                total_owned=v_total,
                world_speed=cfg_world_speed,
                artifact=v_art,
                ts_level=v_ts,
                open_pending=v_pending,
                reserve_steady=reserve_steady,
            )
            if len(fit) < len(rows):
                fit_keys = {row_key(sl) for sl in fit}
                for sl in rows:
                    k = row_key(sl)
                    if k not in fit_keys:
                        surplus_held_keys.add(k)
                print(
                    f"send {name} surplus village={svid} rows={len(fit)}/{len(rows)} home={surplus_home[svid]}",
                    flush=True,
                )
            if len(fit) < len(rows) and _list_kind_for_priority(
                farm_list, rows_by_list.get(list_id, [])
            ) != "oasis":
                # Rows held by the surplus reserve stay due; pause this non-oasis list so it is
                # re-checked every few minutes instead of every round.
                lane.backoff[str(list_id)] = clock() + rng.uniform(*SURPLUS_HOLD_BACKOFF_SECONDS)
            if not fit:
                continue
            rows = fit
            batch = dict(batch, slots=fit)
        if _list_kind_for_priority(farm_list, rows_by_list.get(list_id, [])) == "oasis":
            rows = _guard_fragile_oasis_rows(
                page,
                farm,
                farm_list,
                rows,
                state=state,
                notes=notes,
                alerts=alerts,
                patrol_villages=patrol_villages,
                now=now,
                clock=clock,
                lane=lane,
                stamped=stamped,
                hold_extra=hold_extra,
            )
            send_blocked |= hold_extra
            if not rows:
                continue
            batch = dict(batch, slots=rows)
        # The whole list is only the same thing when every open row is in this batch, held rows included.
        every_open = live_rows(rows_by_list.get(list_id, []))
        whole_ok = {row_key(slot) for slot in rows} == {row_key(slot) for slot in every_open}
        if lane.whole_list_only and not whole_ok:
            if len(live_rows(every_open, send_blocked)) < len(every_open):
                continue  # A held row would go along; the hold is short, try next round.
            rows, whole_ok = every_open, True
        is_oasis_batch = batch_kind == "oasis"
        req_timeout_ms = SEND_REQUEST_TIMEOUT_MS if is_oasis_batch else NON_OASIS_SEND_REQUEST_TIMEOUT_MS
        lane.begin_send()
        try:
            try:
                result = send_rows(
                    page, list_id, [slot["slot_id"] for slot in rows], allow_whole_list=whole_ok,
                    timeout_ms=req_timeout_ms,
                )
            except Exception as error:
                result = {"ok": False, "reason": type(error).__name__, "not_sent": True}
            sent_at = clock()
            if not result.get("ok"):
                reason_str = str(result.get("reason") or "")
                if "arrivals" in result:
                    # The game answered and refused the whole request: these rows wait, the rest of the list does not.
                    if not is_oasis_batch and "足夠" in reason_str:
                        _rvid = farm_list.get("village_id")
                        if _rvid is not None:
                            lane.low_troop_villages[int(_rvid)] = sent_at + LOW_TROOP_VILLAGE_TTL_SECONDS
                        refuse_wait = SURPLUS_HOLD_BACKOFF_SECONDS
                    else:
                        refuse_wait = RETRY_SECONDS
                    for slot in rows:
                        lane.row_retry[row_key(slot)] = sent_at + rng.uniform(*refuse_wait)
                    if classify_list(rows_by_list.get(list_id, []))[0] == "oasis" and "足夠" in reason_str:
                        # A whole refusal does not say which rows are too many: note what this batch needed, and
                        # the troop plan closes from the tail as many rows as the shortfall takes.
                        need: dict = {}
                        for slot in rows:
                            for unit, value in (slot.get("troops") or {}).items():
                                need[unit] = need.get(unit, 0) + int(value or 0)
                        state.setdefault("refused_rows", {})[f"list:{list_id}"] = {"at": sent_at, "need": need, "rows": len(rows)}
                        refused_saved = True
                else:
                    if result.get("not_sent"):
                        wait = TIMEOUT_RETRY_SECONDS if is_oasis_batch else NON_OASIS_TIMEOUT_RETRY_SECONDS
                    else:
                        wait = RETRY_SECONDS
                    lane.backoff[list_id] = sent_at + rng.uniform(*wait)
                if result.get("whole") and not lane.whole_list_only:
                    lane.whole_list_only = True
                    alerts.always(
                        "skipped",
                        "開始鍵只會整張送：之後整張一起送（同一張的列一起計時），清兵後的單列送出改等例行送單",
                    )
                if "arrivals" in result and "足夠" in str(result.get("reason") or ""):
                    # The game refused the whole request for lack of troops: every row in it was skipped.
                    # One line per row, each row at most once per 30 minutes, all in this round's one message.
                    for slot in rows:
                        alerts.every("skipped", row_key(slot), f"{farm._describe(farm_list, slot)}：兵不夠，這列被跳過")
                else:
                    alerts.every("skipped", f"{list_id}:send", f"{name}：送出失敗（{result.get('reason')}）")
                if refused_saved:
                    save_send_state(state, notes, stamped, True)
                    refused_saved = False
                _fvid = farm_list.get("village_id")
                if _fvid is not None and ("足夠" in reason_str or "disabled" in reason_str):
                    lane.surplus_cache.pop(int(_fvid), None)
                    surplus_home.pop(int(_fvid), None)
                print(f"send {name} failed {result.get('reason')} list={list_id} village={farm_list.get('village_id')}", flush=True)
                continue
            times, refused = arrivals_by_key(rows, result.get("arrivals"))
            done = [row_key(slot) for slot in rows if row_key(slot) not in refused]
            for key in refused:
                # No troops for this row now; try it again on its own clock, like the next list click would.
                lane.row_retry[key] = sent_at + rng.uniform(*ROW_REFUSED_RETRY_SECONDS)
            if refused and classify_list(rows_by_list.get(list_id, []))[0] == "oasis":
                # Rows refused one by one: note what the refused rows needed. The troop plan then closes from
                # the tail of the village's oasis rows until that shortfall is covered, as for a whole refusal.
                need: dict = {}
                for slot in rows:
                    if row_key(slot) in refused:
                        for unit, value in (slot.get("troops") or {}).items():
                            need[unit] = need.get(unit, 0) + int(value or 0)
                state.setdefault("refused_rows", {})[f"list:{list_id}"] = {
                    "at": sent_at, "need": need, "rows": len(refused), "partial": True,
                }
                refused_saved = True
            record_sent(state, done, sent_at, rng)
            stamp_grace_sends(state, done, sent_at, times)
            stamped.update(done)
            _svid = farm_list.get("village_id")
            if _svid is not None:
                _svid_i = int(_svid)
                if is_oasis_batch:
                    lane.surplus_cache.pop(_svid_i, None)
                    surplus_home.pop(_svid_i, None)
                elif _svid_i in surplus_home and done:
                    done_set = set(done)
                    hmap = surplus_home[_svid_i]
                    for sl in rows:
                        if row_key(sl) not in done_set:
                            continue
                        for unit, cnt in (sl.get("troops") or {}).items():
                            if int(cnt or 0) > 0 and unit in hmap:
                                hmap[unit] = max(0, int(hmap.get(unit, 0)) - int(cnt))
                    cached_prev = lane.surplus_cache.get(_svid_i)
                    c_ts = cached_prev[0] if cached_prev is not None else sent_at
                    lane.surplus_cache[_svid_i] = (c_ts, dict(hmap), surplus_tribe.get(_svid_i))
            for slot in rows:
                if row_key(slot) in refused:
                    alerts.every("row_failed", row_key(slot), f"{farm._describe(farm_list, slot)}：遊戲沒有發出")
            # Persist send clocks before releasing yield_to_send() so village_plan never pairs
            # post-send home troops with pre-send row_sends.
            save_send_state(state, notes, stamped, refused_saved)
            refused_saved = False
        finally:
            lane.end_send()
        print(f"send {name} rows={len(done)}/{len(rows)} raids={result.get('raids_sent', 0)}", flush=True)
        page.wait_for_timeout(rng.randint(300, 900))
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
    if preempt_wake is not None:
        lane.unblock(waiting_follow)
        return float(preempt_wake)
    wake = next_send_at(sendable_rows(), state, clock(), blocked=blocked)
    waiting = [until for key, until in lane.backoff.items() if live_rows(rows_by_list.get(key, []))]
    waiting += list(lane.row_retry.values())
    lane.unblock(waiting_follow)
    return min([wake] + waiting)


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
