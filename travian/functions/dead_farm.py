"""Function wrapper for dead_farm automation."""

from __future__ import annotations

from travian.automations.dead_farm import run_dead_farm_cycle, to_telegram_message
from travian.store import load as store_load

name = "dead_farm"


def run(page, params=None):
    config = store_load()
    return run_dead_farm_cycle(page, config)


__all__ = ["name", "run", "to_telegram_message"]
