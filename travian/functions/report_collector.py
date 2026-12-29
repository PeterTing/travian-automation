from travian.modules.report_collector import collect
from travian.store import load

name = "report_collector"


def run(page, params=None):
    return collect(page, load())


def telegram_menu(context: dict):
    return None


def resolve_command(data: str, session: dict):
    return None


def to_telegram_message(result: dict) -> str:
    return ""
