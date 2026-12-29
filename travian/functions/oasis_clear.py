"""Separate time-budgeted farm job: oasis_clear."""
from travian.modules.farm_list import start_due_farm_lists
from travian.modules.farm_send import LANE
from travian.store import load, update

name = "oasis_clear"


def run(page, params=None) -> dict:
    config = load()
    auto = config["automations"]["farm_list"]
    if not auto.get("enabled"):
        return {"skipped": True}
    result = start_due_farm_lists(
        page,
        last_sent=auto.get("last_sent") or {},
        patrol=auto.get("patrol") or {},
        rules=auto.get("rules") or {},
        startup=False,
        lane=LANE,
        separate_jobs=True,
        job="clear",
    )
    patrol_state = result.get("patrol") or {}
    if patrol_state:
        def mutate(data):
            data["automations"]["farm_list"]["patrol"] = patrol_state
        update(mutate)
    return result


def telegram_menu(context: dict):
    return None


def resolve_command(data: str, session: dict):
    return None


def to_telegram_message(result: dict, now=None) -> str:
    return result.get("alert_text") or ""
