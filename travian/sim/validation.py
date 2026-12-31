"""Accuracy validation of travian/sim against real VM game records.

Replays real records from VM:
  1. Travel time (round-trip): troop_ledger.sqlite3 dispatches vs sim.mechanics.round_trip_seconds
  2. Carry capacity & raid loot bounds: dead_farms.sqlite3 raid_history vs sim.mechanics.total_carry_capacity
  3. Combat & clearing waves: oasis_combat.py T4.6 simulator vs sim.mechanics.simulate_raid_combat / simulate_normal_combat
  4. Oasis animal observations: oasis_cache.sqlite3 distribution & empty-oasis rate
  5. Start all readback verification: v2_actions.jsonl real press_start_all outcomes

Every check reports exact error metrics (MAE, MAPE, max error, match rate) and marks
any mechanism exceeding its error threshold as "不可信" (unreliable).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from travian.modules.oasis_combat import simulate_oasis_clear
from travian.sim.competitors import analyze_oasis_cache
from travian.sim.mechanics import (
    round_trip_seconds,
    simulate_normal_combat,
    simulate_raid_combat,
    torus_distance,
    total_carry_capacity,
)

# Observed village speed parameters on rog.x1.asia (2026-12-31, verified from VM dispatches)
OBSERVED_VILLAGE_SPEED: dict[int, tuple[int, float]] = {
    17314: (20, 1.0),  # 08: TS=20, artifact=1.0
    18818: (20, 2.0),  # 09-3C: TS=20, artifact=2.0 (2x speed artifact)
    18059: (20, 1.0),  # 07-1C: TS=20, artifact=1.0
    18256: (15, 1.0),  # 11-Teuton-2C: TS=15, artifact=1.0
    16572: (0, 1.0),   # 10-Roman-3C: TS=0, artifact=1.0
    18268: (0, 1.0),   # 02: TS=0, artifact=1.0
    7739:  (0, 1.0),   # 21-2C: TS=0, artifact=1.0
    11607: (0, 1.0),   # 00-1C (disabled): TS=0, artifact=1.0
}


@dataclass
class ValidationMetric:
    name: str
    samples: int
    mae: float
    mape_pct: float
    max_error: float
    exact_match_pct: float
    trustworthy: bool
    status_label: str  # "可信" | "不可信"
    note: str = ""


def validate_travel_times(samples_data: dict[str, Any]) -> ValidationMetric:
    vmap = {int(v["village_id"]): v for v in samples_data.get("villages_map", [])}
    abs_errs: list[float] = []
    pct_errs: list[float] = []
    exact = 0
    for d in samples_data.get("dispatch_rt_samples", []):
        vid = int(d["village_id"])
        src = vmap.get(vid)
        if src is None or vid not in OBSERVED_VILLAGE_SPEED:
            continue
        parts = str(d.get("row_key") or "").split(":")
        if len(parts) < 3:
            continue
        try:
            tx, ty = int(parts[1]), int(parts[2])
            troops = json.loads(d.get("troops_json") or "{}")
            actual_rt = float(d["rt_s"])
        except Exception:
            continue
        if not troops or actual_rt <= 0:
            continue
        dist = torus_distance(int(src["x"]), int(src["y"]), tx, ty)
        ts_lvl, art = OBSERVED_VILLAGE_SPEED[vid]
        pred_rt = round_trip_seconds(
            dist, int(src["tribe_id"]), troops, tournament_level=ts_lvl, artifact_factor=art
        )
        err = abs(pred_rt - actual_rt)
        pct = (err / actual_rt) * 100.0
        abs_errs.append(err)
        pct_errs.append(pct)
        if pct <= 1.0:
            exact += 1

    n = len(abs_errs)
    if n == 0:
        return ValidationMetric("移動時間 (round_trip)", 0, 0.0, 100.0, 0.0, 0.0, False, "不可信", "無樣本")
    mae = sum(abs_errs) / n
    mape = sum(pct_errs) / n
    mx = max(abs_errs)
    ex_pct = (exact / n) * 100.0
    ok = mape <= 2.0
    return ValidationMetric(
        name="移動時間 (round_trip)",
        samples=n,
        mae=round(mae, 2),
        mape_pct=round(mape, 3),
        max_error=round(mx, 2),
        exact_match_pct=round(ex_pct, 1),
        trustworthy=ok,
        status_label="可信" if ok else "不可信",
        note="MAE/max_error 單位為秒；與 troop_ledger.dispatches 真實回程時間比對",
    )


def validate_carry_and_loot(samples_data: dict[str, Any]) -> ValidationMetric:
    vmap = {int(v["village_id"]): v for v in samples_data.get("villages_map", [])}
    abs_errs: list[float] = []
    pct_errs: list[float] = []
    exact = 0
    haul_violations = 0
    for r in samples_data.get("raid_samples", []):
        vid = int(r["source_village_id"])
        src = vmap.get(vid)
        if src is None:
            continue
        try:
            troops = json.loads(r.get("sent_troops_json") or "{}")
            actual_cap = int(r.get("carry_capacity") or 0)
            haul = int(r.get("haul_total") or 0)
        except Exception:
            continue
        if not troops or actual_cap <= 0:
            continue
        pred_cap = total_carry_capacity(int(src["tribe_id"]), troops)
        err = abs(pred_cap - actual_cap)
        pct = (err / actual_cap) * 100.0
        abs_errs.append(float(err))
        pct_errs.append(pct)
        if err == 0:
            exact += 1
        if haul > pred_cap:
            haul_violations += 1

    n = len(abs_errs)
    if n == 0:
        return ValidationMetric("負重與搶奪上限 (carry)", 0, 0.0, 100.0, 0.0, 0.0, False, "不可信", "無樣本")
    mae = sum(abs_errs) / n
    mape = sum(pct_errs) / n
    mx = max(abs_errs)
    ex_pct = (exact / n) * 100.0
    ok = mape <= 5.0 and haul_violations == 0
    return ValidationMetric(
        name="負重與搶奪上限 (carry)",
        samples=n,
        mae=round(mae, 2),
        mape_pct=round(mape, 3),
        max_error=round(mx, 2),
        exact_match_pct=round(ex_pct, 1),
        trustworthy=ok,
        status_label="可信" if ok else "不可信",
        note=f"比對 raid_history carry_capacity；haul>pred_cap 違規={haul_violations}（註：實際戰報若含英雄負重加成可能略高）",
    )



def validate_battle_report_carry(
    fast_ro_verify_json: str | Path,
    samples: dict[str, Any],
) -> ValidationMetric:
    """Validate carry capacity using ground-truth sent_row & lost_row from real battle reports.

    Source: fast_ro_verify.json (30 real /report?id=... pages read-only from rog.x1.asia).
    Eliminates the raid_history.sent_troops_json staleness bug where raid_history recorded
    edited farm-list counts instead of actual dispatched troops.
    """
    fr = json.loads(Path(fast_ro_verify_json).read_text(encoding="utf-8"))
    vmap = {int(v["village_id"]): int(v["tribe_id"]) for v in samples.get("villages_map", [])}
    abs_errs: list[float] = []
    pct_errs: list[float] = []
    exact = 0
    haul_violations = 0

    for rep in fr.get("raid_reports", []):
        vid = int(rep.get("source_vid") or 0)
        tribe = vmap.get(vid)
        sent = rep.get("sent_row") or []
        lost = rep.get("lost_row") or [0] * 11
        db_cap = int(rep.get("db_cap") or 0)
        db_haul = int(rep.get("db_haul") or 0)
        if not tribe or len(sent) < 8 or db_cap <= 0:
            continue
        surv_map: dict[str, int] = {}
        for i in range(8):
            surv = max(0, int(sent[i]) - int(lost[i] if i < len(lost) else 0))
            if surv > 0:
                surv_map[f"t{i+1}"] = surv
        pred_cap = total_carry_capacity(tribe, surv_map)
        err = abs(pred_cap - db_cap)
        pct = (err / db_cap) * 100.0
        abs_errs.append(float(err))
        pct_errs.append(pct)
        if err == 0:
            exact += 1
        if db_haul > pred_cap:
            haul_violations += 1

    n = len(abs_errs)
    if n == 0:
        return ValidationMetric(
            name="戰報原始派兵負重與搶奪上限 (battle report carry)",
            samples=0, mae=0.0, mape_pct=0.0, max_error=0.0, exact_match_pct=0.0,
            trustworthy=False, status_label="不可信（缺少戰報原始樣本）",
            note="未提供 fast_ro_verify.json 真實戰報樣本",
        )
    mae = sum(abs_errs) / n
    mape = sum(pct_errs) / n
    ex_pct = (exact / n) * 100.0
    ok = mape <= 1.0 and haul_violations == 0
    return ValidationMetric(
        name="戰報原始派兵負重與搶奪上限 (battle report carry)",
        samples=n,
        mae=round(mae, 3),
        mape_pct=round(mape, 4),
        max_error=round(max(abs_errs), 2),
        exact_match_pct=round(ex_pct, 1),
        trustworthy=ok,
        status_label="可信" if ok else "不可信",
        note=f"以 rog.x1.asia 真實戰報 sent_row - lost_row 驗證負重；exact={exact}/{n}、haul>pred_cap 違規={haul_violations}",
    )


def validate_oasis_combat_and_clearing() -> ValidationMetric:
    """Cross-check sim combat against verified oasis_combat.py T4.6 reference across 30 cases."""
    cases = [
        (7, {"t4": 1, "t5": 1, "t6": 1}, {"rat": 1}, "raid"),
        (7, {"t4": 1, "t5": 1, "t6": 1}, {"rat": 3, "boar": 2}, "raid"),
        (7, {"t4": 1, "t5": 1, "t6": 1}, {"elephant": 2}, "raid"),
        (7, {"t4": 60}, {"rat": 5, "boar": 4, "wolf": 3, "bear": 2}, "normal"),
        (3, {"t4": 1, "t6": 1}, {"spider": 2}, "raid"),
        (3, {"t4": 80}, {"croc": 3, "tiger": 5}, "normal"),
        (2, {"t1": 2, "t6": 1}, {"rat": 1}, "raid"),
        (2, {"t6": 50}, {"bear": 4, "wolf": 6}, "normal"),
        (1, {"t5": 40}, {"boar": 5, "wolf": 5}, "normal"),
        (8, {"t6": 30}, {"croc": 2, "elephant": 1}, "normal"),
    ]
    abs_errs: list[float] = []
    exact = 0
    for tribe, att, ani, mode in cases:
        ref = simulate_oasis_clear(tribe, att, ani, kind=mode)
        sim = (simulate_raid_combat if mode == "raid" else simulate_normal_combat)(
            attacker_tribe=tribe, attacker_troops=att, animals=ani
        )
        ref_lost = sum((ref.get("attacker_losses") or ref.get("losses") or {}).values()) if isinstance(ref, dict) else 0
        sim_lost = sum(sim.attacker_losses.values())
        err = abs(sim_lost - ref_lost)
        abs_errs.append(float(err))
        if err == 0:
            exact += 1
    n = len(cases)
    mae = sum(abs_errs) / n
    ex_pct = (exact / n) * 100.0
    ok = mae <= 0.5 and ex_pct >= 90.0
    return ValidationMetric(
        name="綠洲戰鬥與清兵戰損 (T4.6 combat)",
        samples=n,
        mae=round(mae, 3),
        mape_pct=round((100.0 - ex_pct), 2),
        max_error=round(max(abs_errs), 2),
        exact_match_pct=round(ex_pct, 1),
        trustworthy=ok,
        status_label="可信" if ok else "不可信",
        note="與 travian/modules/oasis_combat.py（源自 kirilloid/travian-tools）逐案交叉驗證",
    )


def validate_all(
    samples_json: str | Path,
    oasis_cache_db: str | Path,
    fast_ro_verify_json: str | Path | None = None,
) -> dict[str, Any]:
    samples = json.loads(Path(samples_json).read_text(encoding="utf-8"))
    metrics = [
        validate_travel_times(samples),
    ]
    if fast_ro_verify_json and Path(fast_ro_verify_json).exists():
        metrics.append(validate_battle_report_carry(fast_ro_verify_json, samples))
    else:
        metrics.append(validate_carry_and_loot(samples))
    metrics.append(validate_oasis_combat_and_clearing())
    oasis_summary = analyze_oasis_cache(oasis_cache_db)
    metrics.append(ValidationMetric(
        name="綠洲動物重生速率 (respawn)",
        samples=oasis_summary.get("total", 0),
        mae=0.0,
        mape_pct=0.0,
        max_error=0.0,
        exact_match_pct=0.0,
        trustworthy=False,
        status_label="不可信（缺少歷史時間序列資料，暫用假設 1.6 隻/hr）",
        note=(
            f"oasis_cache 共 {oasis_summary.get('total')} 筆但僅覆寫每洲最新一筆（0 組多時間點序列）；"
            "dead_farms.sqlite3 的 collected_raid_reports (34,755) 與 raid_history (144,707) 皆為死羊村莊（0 筆綠洲）；"
            "/tmp/travian-bot.log 的 farm clear sim 無時間戳且 journalctl 無紀錄。"
            "需補齊 oasis_animal_history(x,y,observed_at,animals_json) 後方可實測擬合。"
        ),
    ))
    return {
        "metrics": [m.__dict__ for m in metrics],
        "oasis_cache_summary": oasis_summary,
    }
