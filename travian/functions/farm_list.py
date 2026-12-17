"""Start due farm lists from named intervals and stored last_sent."""

import time

from travian.modules.farm_list import start_due_farm_lists
from travian.store import load, update

name = "farm_list"


def run(page, params: dict) -> dict:
    config = load()
    auto = config["automations"]["farm_list"]
    now = time.time()
    result = start_due_farm_lists(
        page,
        last_sent=auto.get("last_sent") or {},
        next_due=auto.get("next_due") or {},
        patrol=auto.get("patrol") or {},
        now=now,
    )
    result["action"] = params.get("action") or "start"
    if result.get("last_sent") is not None:
        due_map = {
            str(key): float(value)
            for key, value in (result.get("next_due") or {}).items()
        }
        future = [stamp for stamp in due_map.values() if stamp > time.time()]
        soonest = min(future) if future else time.time() + 60
        overdue = False
        sent_map = result.get("last_sent") or {}
        for item in result.get("lists_skipped") or []:
            if item.get("reason") in {"empty", "not due"}:
                continue
            key = str((item.get("farm_list") or {}).get("id"))
            stamp = sent_map.get(key)
            if stamp is not None and time.time() - float(stamp) >= 11 * 60:
                overdue = True
                break
        if overdue:
            soonest = min(soonest, time.time() + 20)
        elif any(item.get("reason") == "disabled" for item in result.get("lists_skipped") or []):
            soonest = min(soonest, time.time() + 45)
        wake = max(time.time() + 15, soonest)

        patrol_state = result.get("patrol") or {}

        def mutate(data, sent=result["last_sent"], nxt=due_map, when=wake, patrol=patrol_state):
            data["automations"]["farm_list"]["last_sent"] = {
                str(key): float(value) for key, value in sent.items()
            }
            data["automations"]["farm_list"]["next_due"] = nxt
            data["automations"]["farm_list"]["patrol"] = patrol
            data["clocks"]["farm_list"] = when

        update(mutate)
    return result


def telegram_menu(context: dict):
    return None


def resolve_command(data: str, session: dict):
    return None


def to_telegram_message(result: dict) -> str:
    if result.get("error"):
        return f"Farm lists failed: {result['error']}"
    started = result.get("lists_started") or []
    skipped = result.get("lists_skipped") or []
    pruned = result.get("deactivated") or 0
    parts = []
    clears = result.get("patrol_sent") or []
    if clears:
        parts.append(
            "清兵 "
            + ", ".join(
                f"{item.get('tribe') or ''}{item['unit']}×{item['count']} → {item['x']}|{item['y']}"
                for item in clears
            )
            + "。"
        )
    stopped = result.get("patrol_stopped") or []
    if stopped:
        parts.append(
            "紅劍還在，已關掉 "
            + ", ".join(f"{item['name']} {item['x']}|{item['y']}" for item in stopped)
            + "。"
        )
    if started:
        names = ", ".join(
            f"{item['farm_list'].get('name', '?')} ({item.get('raids_sent', 0)})" for item in started
        )
        parts.append(f"Sent: {names}.")
    if skipped:
        waiting = [item for item in skipped if item.get("reason") == "not due"]
        other = [
            item
            for item in skipped
            if item.get("reason") not in {"not due", "click timeout", "empty"}
        ]
        if waiting:
            parts.append(
                "Waiting: "
                + ", ".join(item["farm_list"].get("name", "?") for item in waiting)
                + "."
            )
        if other:
            parts.append(
                "Skipped: "
                + ", ".join(
                    f"{item['farm_list'].get('name', '?')} ({item.get('reason')})" for item in other
                )
                + "."
            )
    if pruned:
        parts.append(f"Deactivated unsafe: {pruned}.")
    if parts:
        return " ".join(parts)
    if result.get("started"):
        return f"Farm lists started. Raids sent: {result.get('raids_sent', 0)}."
    if result.get("reason") in {"click timeout", "nothing due"}:
        return ""
    return f"Farm lists not started: {result.get('reason', 'unknown')}."
