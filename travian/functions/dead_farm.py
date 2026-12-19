"""Function wrapper for dead_farm automation."""

from __future__ import annotations

from travian.automations.dead_farm import run_dead_farm_cycle
from travian.store import load as store_load

name = "dead_farm"


def run(page, params=None):
    config = store_load()
    return run_dead_farm_cycle(page, config)


def to_telegram_message(result: dict, now: float | None = None) -> str:
    if result.get("skipped"):
        return f"死羊自動化略過：{result.get('reason', '未啟用')}"
    mode = "乾跑" if result.get("dry_run") else "實跑"
    return (
        f"死羊自動化（{mode}）完成：新偵測 {result.get('discovered_candidates', 0)} 村、"
        f"偵察排程 {len(result.get('scout_dispatches', []))} 筆、"
        f"已規劃 {len(result.get('per_village_plans', {}))} 個發兵村。"
    )
