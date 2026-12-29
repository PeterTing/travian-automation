"""Schedule independent report collection while dead-farm automation is enabled."""

name = "report_collector"


def run(config: dict, now: float) -> dict | None:
    from travian.automations.dead_farm import is_enabled
    farm = ((config.get("automations") or {}).get("farm_list") or {}).get("enabled")
    if not is_enabled(config) and not farm:
        return None
    if now < float((config.get("clocks") or {}).get(name) or 0):
        return None
    return {"function": name, "params": {"action": "collect"}}


def telegram_menu(config: dict):
    return []


def resolve_command(data: str, session: dict):
    return None


def to_telegram_message(result: dict) -> str:
    return ""
