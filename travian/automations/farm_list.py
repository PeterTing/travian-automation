"""Shared farm-list run. Hearing the result is a separate per-chat switch."""

from travian.functions.farm_list import to_telegram_message as farm_message
from travian.keyboard import button
from travian.modules.patrol import (
    NO_CLEAR_TRIBES,
    TRIBE_NAMES,
    UNITS,
    clear_choice,
    next_unit,
    normalize_patrol,
)
from travian.store import update

name = "farm_list"
COUNTS = (50, 100, 200, 300)


def run(config: dict, now: float) -> dict | None:
    auto = config["automations"]["farm_list"]
    if not auto["enabled"]:
        return None
    if now < float(config["clocks"].get("farm_list") or 0):
        return None
    return {"function": "farm_list", "params": {"action": "check"}}


def telegram_menu(config: dict):
    """One farm block. Clearing troops follow each village's tribe, not the account."""
    auto = config["automations"]["farm_list"]
    patrol = normalize_patrol(auto.get("patrol"))
    count = patrol["count"]
    farm_state = "開" if auto["enabled"] else "關"
    patrol_state = "開" if patrol["enabled"] else "關"
    account = TRIBE_NAMES.get(patrol.get("account_tribe"), "下一輪讀取")
    owned = {}
    for info in (patrol.get("villages") or {}).values():
        tribe = info.get("tribe")
        if tribe in UNITS:
            owned[tribe] = owned.get(tribe, 0) + 1
    rows = [
        [
            button(f"羊單：{farm_state}", "au:farm:" + ("0" if auto["enabled"] else "1")),
            button(f"清兵：{patrol_state}", "au:fp:" + ("0" if patrol["enabled"] else "1")),
        ],
        [button("送單：每列 10:00–10:40 隨機，10:50 必送；檢查每 45–90 秒", "au:farmn")],
        [button(f"帳號英雄：{account}。兵跟村莊走", "au:farmn")],
        [button(f"每村數量：{count}", "au:farmn")],
        [button(str(item), f"au:fc:{item}") for item in COUNTS],
    ]
    for tribe in (1, 2, 3, 6, 7, 8):
        _field, _count, tribe_name, unit_name = clear_choice(patrol, tribe)
        label = tribe_name
        if owned.get(tribe):
            label += f" {owned[tribe]}村"
        if tribe in NO_CLEAR_TRIBES:
            unit_name = "不清兵"
        rows.append([button(f"{label}：{unit_name}", "au:farmn")])
    return rows


def resolve_command(data: str, session: dict):
    if data == "au:farmn":
        return {"type": "menu", "menu": "automations"}
    parts = data.split(":")
    if parts[:2] == ["au", "farm"] and len(parts) == 3:
        enabled = parts[2] == "1"

        def mutate(config):
            config["automations"]["farm_list"]["enabled"] = enabled
            if enabled:
                config["clocks"]["farm_list"] = 0

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    if parts[:2] == ["au", "fp"] and len(parts) == 3:
        enabled = parts[2] == "1"

        def mutate(config):
            patrol = config["automations"]["farm_list"].setdefault("patrol", {})
            patrol["enabled"] = enabled

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    if parts[:2] == ["au", "fc"] and len(parts) == 3:
        count = int(parts[2])
        if count not in COUNTS:
            return {"type": "menu", "menu": "automations"}

        def mutate(config):
            patrol = config["automations"]["farm_list"].setdefault("patrol", {})
            patrol["count"] = count

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    if parts[:2] == ["au", "fu"] and len(parts) == 3 and parts[2].isdigit():
        tribe = int(parts[2])
        if tribe not in UNITS:
            return {"type": "menu", "menu": "automations"}

        def mutate(config):
            current = normalize_patrol(config["automations"]["farm_list"].get("patrol"))
            chosen = next_unit(current, tribe)
            if chosen:
                current["units"][str(tribe)] = chosen
            config["automations"]["farm_list"]["patrol"] = current

        update(mutate)
        return {"type": "menu", "menu": "automations"}
    return None


def to_telegram_message(result: dict) -> str:
    return farm_message(result)
