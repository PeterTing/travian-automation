"""Schedule queued oasis_clear work."""
name = "oasis_clear"


def run(config: dict, now: float) -> dict | None:
    autos = config.get("automations") or {}
    farm = autos.get("farm_list") or {}
    if not farm.get("enabled") or not (autos.get(name) or {}).get("enabled", True):
        return None
    if not (farm.get("rules") or {}).get("clear_queue"):
        return None
    if now < float((config.get("clocks") or {}).get(name) or 0):
        return None
    return {"function": name, "params": {"action": "clear"}}


def telegram_menu(config: dict):
    return []


def resolve_command(data: str, session: dict):
    return None


def to_telegram_message(result: dict) -> str:
    return ""
