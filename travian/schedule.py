"""Enqueue due automations and per-chat notification checks."""

import random
import time

from travian.automations import AUTOMATIONS
from travian.notifications import NOTIFICATIONS
from travian.store import load, update


def enqueue_due(tasks, inflight, now: float | None = None) -> None:
    from travian.v2.live_runner import V1_SUPPRESSED_AUTOMATIONS, is_v2_live_enabled

    now = time.time() if now is None else now
    config = load()
    v2_live = is_v2_live_enabled()
    for module in AUTOMATIONS.values():
        if v2_live and module.name in V1_SUPPRESSED_AUTOMATIONS:
            continue
        task = module.run(config, now)
        if task is None:
            continue
        key = f"automation:{module.name}"
        if not inflight.try_acquire(key):
            continue
        auto = config["automations"][module.name]
        if module.name == "farm_list":
            # The pass writes the real wake time from each list's 9–11 minute clock.
            # This 20s value only applies if that write does not happen.
            delay = 20
        elif module.name in ("oasis_clear", "farm_trim"):
            # The queued task itself prevents duplicates; run short follow-up jobs promptly.
            delay = 5
        else:
            low, high = sorted((int(auto["interval_min"]), int(auto["interval_max"])))
            delay = random.randint(low, high)
        when = time.time() + delay

        def mutate(data, clock=module.name, due=when):
            data["clocks"][clock] = due

        task["requester"] = {"kind": "automation", "name": module.name}
        task["inflight"] = key
        # Persist the task before advancing its clock, so a crash cannot lose it.
        tasks.put(task)
        update(mutate)
        print(f"queued {module.name}", flush=True)
        if module.name == "dead_farm":
            consume = getattr(module, "consume_trigger", None)
            if callable(consume):
                consume()
    for chat_id in config["allow_chat_ids"]:
        chat_id = str(chat_id)
        for module in NOTIFICATIONS.values():
            task = module.run(config, chat_id, now)
            if task is None:
                continue
            key = f"notification:{module.name}:{chat_id}"
            if not inflight.try_acquire(key):
                continue
            when = time.time() + module.INTERVAL

            def mutate(data, clock=key, due=when):
                data["clocks"][clock] = due

            update(mutate)
            task["requester"] = {"kind": "notification", "name": module.name, "chat_id": chat_id}
            task["inflight"] = key
            tasks.put(task)
            print(f"queued {module.name} for {chat_id}", flush=True)


def reschedule_automation_after_finish(name: str, *, now: float | None = None) -> None:
    """Set the next automation clock AFTER a run finishes so long runs never chain back-to-back."""
    if not name or name == "farm_list":
        return
    config = load()
    auto = (config.get("automations") or {}).get(name) or {}
    if "interval_min" not in auto or "interval_max" not in auto:
        return
    low, high = sorted((int(auto["interval_min"]), int(auto["interval_max"])))
    delay = random.randint(low, high)
    when = (time.time() if now is None else float(now)) + delay

    def mutate(data, clock=name, due=when):
        data.setdefault("clocks", {})[clock] = due

    update(mutate)

# The single clock for routine sending. The separate send browser and the check-lane
# cover both consult this persisted clock; neither decides its own sending rhythm.
# Routine Start all cadence is 5 minutes so oasis rows (short round trips) are re-sent
# about every 5 minutes; 10 minutes left active oasis rows idle past their return.
START_ALL_INTERVAL_SECONDS = 10 * 60
START_ALL_SHORT_INTERVAL_SECONDS = 10 * 60
START_ALL_RETRY_SECONDS = 60
_START_ALL_LOCK = __import__("threading").RLock()


def _start_all_state() -> dict:
    from travian.store import load
    value = (load().get("clocks") or {}).get("start_all")
    return dict(value) if isinstance(value, dict) else {"next_at": float(value or 0)}


def start_all_due(now: float | None = None) -> tuple[bool, float]:
    now = time.time() if now is None else float(now)
    nxt = float(_start_all_state().get("next_at") or 0)
    return now >= nxt, nxt


def schedule_start_all(now: float, *, success: bool, partial: bool = False, oasis_refused: bool = False) -> float:
    from travian.store import update
    if success:
        # Keep the cadence aligned to the start of the press so UI duration does not drift it.
        # If idle oasis rows were refused, the same clock brings the next Start all forward.
        delay = START_ALL_SHORT_INTERVAL_SECONDS if oasis_refused else START_ALL_INTERVAL_SECONDS
    else:
        delay = START_ALL_RETRY_SECONDS
    nxt = float(now) + delay

    def mutate(data):
        data.setdefault("clocks", {})["start_all"] = {
            "next_at": nxt, "last_at": float(now), "success": bool(success), "partial": bool(partial)
        }

    update(mutate)
    return nxt
