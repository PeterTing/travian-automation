"""Farm-list check round. Routine sends run in the send lane (modules/farm_send).

Regular sends stay quiet; Telegram only hears about problems.
"""

import random
import time

from travian.modules.farm_list import start_due_farm_lists
from travian.modules.farm_send import LANE
from travian.store import load, update

name = "farm_list"
# The check lane runs again 45-90 seconds after a round ends.
CHECK_GAP_SECONDS = (45, 90)
ERROR_COOLDOWN_SECONDS = 15 * 60
_last_error: dict[str, float] = {}


def run(page, params: dict) -> dict:
    config = load()
    auto = config["automations"]["farm_list"]
    startup = not LANE.init_done.is_set()
    result = start_due_farm_lists(
        page,
        last_sent=auto.get("last_sent") or {},
        patrol=auto.get("patrol") or {},
        rules=auto.get("rules") or {},
        now=time.time(),
        startup=startup,
        separate_jobs=True,
    )
    result["action"] = params.get("action") or "check"
    wake = time.time() + random.uniform(*CHECK_GAP_SECONDS)
    patrol_state = result.get("patrol") or {}

    def mutate(data, when=wake, patrol=patrol_state):
        if patrol:
            data["automations"]["farm_list"]["patrol"] = patrol
        data["clocks"]["farm_list"] = when
        queued_rules = data["automations"]["farm_list"].get("rules") or {}
        if queued_rules.get("clear_queue"):
            data["clocks"]["oasis_clear"] = 0
        if queued_rules.get("trim_queue"):
            data["clocks"]["farm_trim"] = 0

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
        return f"【執行錯誤】\n- 羊單檢查這一輪失敗：{message[:300]}"
    return result.get("alert_text") or ""
