"""Enqueue due automations and per-chat notification checks."""

import random
import time

from travian.automations import AUTOMATIONS
from travian.notifications import NOTIFICATIONS
from travian.store import load, update


def enqueue_due(tasks, inflight, now: float | None = None) -> None:
    now = time.time() if now is None else now
    config = load()
    for module in AUTOMATIONS.values():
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
