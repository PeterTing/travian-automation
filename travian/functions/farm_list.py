"""Farm-list round. Regular sends stay quiet; Telegram only hears about problems."""

import time

from travian.modules.farm_list import start_due_farm_lists
from travian.store import load, update

name = "farm_list"
QUIET_SKIPS = {"empty", "not due", "inactive"}
ERROR_COOLDOWN_SECONDS = 15 * 60
_last_error: dict[str, float] = {}


def run(page, params: dict) -> dict:
    config = load()
    auto = config["automations"]["farm_list"]
    now = time.time()
    result = start_due_farm_lists(
        page,
        last_sent=auto.get("last_sent") or {},
        next_due=auto.get("next_due") or {},
        patrol=auto.get("patrol") or {},
        rules=auto.get("rules") or {},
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
            if item.get("reason") in QUIET_SKIPS:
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


def _error_kind(message: str) -> str:
    text = message.split("\n", 1)[0]
    return text.split(":", 1)[0][:60]


def to_telegram_message(result: dict, now: float | None = None) -> str:
    """Only problems. The same kind of error is sent at most once per 15 minutes."""
    if result.get("error"):
        now = time.time() if now is None else now
        message = str(result["error"])
        kind = _error_kind(message)
        last = _last_error.get(kind)
        if last is not None and now - last < ERROR_COOLDOWN_SECONDS:
            return ""
        _last_error[kind] = now
        return f"【執行錯誤】\n- 羊單這一輪失敗：{message[:300]}"
    return result.get("alert_text") or ""
