#!/usr/bin/env python3
"""Offline allocation simulation for the v2 efficiency spec (READ-ONLY, no game access).

Compares, per village, on current persisted data:
  A. current_v2   : the current ListOrganizer same_unit plan (floor sizing + concave upsize)
  B. marginal     : greedy marginal-gain allocation across dead farms AND oases on one scale
                  (oasis rows are all-or-nothing and use the village canonical composition)
  C. marginal_dyn : B, but oasis value uses a dynamic competition factor from oasis_cache history
Scores every method with ONE evaluator (expected resources/hour).
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.v2_shadow import (  # noqa: E402
    load_clearing_evidence_ro,
    load_freshest_farm_list_structure,
    load_readonly_v1_intel,
    overlay_live_troop_ledger,
)
from travian.v2.list_organizer import ListOrganizer  # noqa: E402
from travian.v2.rules import (  # noqa: E402
    ANIMAL_REWARDS,
    DISABLED_VILLAGES,
    OASIS_TYPE_BASE_REWARD_PER_HR,
    attack_floor,
    classify_slot_is_oasis,
    configured_send_interval,
    is_asi,
    is_holding_list_name,
    round_trip_hours,
    unit_stat,
)

CYCLE_H = configured_send_interval() / 3600.0


def load_history(v1_data: Path):
    df = sqlite3.connect(f"file:{v1_data / 'dead_farms.sqlite3'}?mode=ro", uri=True)
    vid_xy = {int(v): f"{int(x)}|{int(y)}" for v, x, y in df.execute("select village_id, x, y from dead_farm_targets")}
    hist: dict[str, list[tuple[float, float, float, dict]]] = {}
    for vid, t, haul, cap, sent in df.execute(
        "select village_id, raided_at, haul_total, carry_capacity, sent_troops_json from raid_history where raided_at >= ? order by raided_at",
        (time.time() - 48 * 3600,),
    ):
        xy = vid_xy.get(int(vid))
        if xy:
            try:
                st = {u: int(n) for u, n in json.loads(sent or "{}").items() if int(n or 0) > 0}
            except Exception:
                st = {}
            hist.setdefault(xy, []).append((float(t), float(haul or 0), float(cap or 0), st))
    df.close()
    return hist


def dead_params(xy, hist, tgt):
    """Return (stock_cap, prod_per_h, last_t) for loot(dt) = min(stock_cap, prod*dt)."""
    h = hist.get(xy, [])
    lootable = float(getattr(tgt, "lootable", 0) or 0) if tgt else 0.0
    if len(h) >= 3:
        rates = []
        full_hauls = []
        for (t0, _, _, _), (t1, haul, cap, _) in zip(h, h[1:]):
            dt_h = max(1 / 60, (t1 - t0) / 3600.0)
            if cap > 0 and haul >= 0.95 * cap:
                full_hauls.append(haul)
            else:
                rates.append(haul / dt_h)
        if rates:
            prod = sorted(rates)[len(rates) // 2]
        elif full_hauls:
            # always full: production at least max full haul / median interval
            ivs = sorted(max(1 / 60, (b[0] - a[0]) / 3600.0) for a, b in zip(h, h[1:]))
            prod = max(full_hauls) / ivs[len(ivs) // 2]
        else:
            prod = 50.0
        stock_cap = max([x[1] for x in h] + [lootable, 200.0]) * (3.0 if full_hauls else 1.5)
        return stock_cap, max(5.0, prod), h[-1][0]
    if lootable > 0:
        return max(lootable, 200.0), max(20.0, lootable / 24.0), None
    return 600.0, 40.0, None


def oasis_history_factor(v1_data: Path) -> dict[str, float]:
    """Dynamic competition proxy: share of recent oasis_cache reads with animals present is not stored
    historically (oasis_cache keeps only the latest row), so use latest animals vs type base."""
    return {}


def main():
    v1_data = Path(sys.argv[1] if len(sys.argv) > 1 else "/home/box/travian-automation/data")
    snap = sys.argv[2] if len(sys.argv) > 2 else "data/v2/base_snapshot.json"
    villages, slots, meta = load_freshest_farm_list_structure(snapshot_json=snap)
    targets, om, rs = load_readonly_v1_intel(v1_data)
    villages, slots, _ = overlay_live_troop_ledger(v1_data_dir=v1_data, villages=villages, slots=slots)
    load_clearing_evidence_ro(v1_data_dir=v1_data, oasis_meta=om)
    from travian.v2.budget_loader import load_v1_budget_data_ro
    load_v1_budget_data_ro(v1_data_dir=v1_data, villages=villages, slots=slots)
    hist = load_history(v1_data)
    now = time.time()

    planA = ListOrganizer(mode="same_unit").organize(
        villages=villages, slots=slots, targets=targets, oasis_meta=om, raid_stats=rs
    )

    # Build candidate rows per village (same eligibility as planner: skip holding non-oasis, ASI, swords)
    cands: dict[int, dict[str, dict]] = {}
    for s in slots:
        vid = s.village_id
        if vid in DISABLED_VILLAGES or vid not in villages:
            continue
        tgt = targets.get(s.xy)
        if is_asi(tgt):
            continue
        oasis = classify_slot_is_oasis(s, om)
        if is_holding_list_name(s.list_name) and not oasis:
            continue
        if s.icon in (2, 3):
            continue
        v = villages[vid]
        units = {u: n for u, n in s.troops.items() if n > 0}
        u = next(iter(units)) if units else None
        if not oasis and (u is None or unit_stat(v.tribe, u)[1] <= 0):
            ranked = [k for k in ("t4", "t6", "t5", "t1", "t2", "t3") if v.total_troops.get(k, 0) >= 2 and unit_stat(v.tribe, k)[1] > 0]
            u = ranked[0] if ranked else "t1"
        c = cands.setdefault(vid, {})
        if s.xy in c and not s.active:
            continue
        from travian.v2.rules import planned_oasis_troops
        fixed_units = planned_oasis_troops(units, vid, v.name) if oasis else dict(units)
        c[s.xy] = {"xy": s.xy, "oasis": oasis, "unit": u, "dist": float(s.distance or 5.0),
                   "was_active": s.active, "cur": fixed_units,
                   "clearing_ok": bool(om.get(s.xy) and om[s.xy].clearing_verified) or (oasis and s.active)}

    def carry(v, u):
        return unit_stat(v.tribe, u)[1]

    def value_fn(v, row):
        """Expected resources per wave as function of troop count n."""
        u = row["unit"]
        c = carry(v, u)
        if row["oasis"]:
            m = om.get(row["xy"])
            animals = m.animals if m else {}
            if animals:
                rew = sum(int(n) * ANIMAL_REWARDS.get(k.lower(), 40) for k, n in animals.items())
            else:
                rew = OASIS_TYPE_BASE_REWARD_PER_HR.get((m.oasis_type if m else "").lower(), 140.0) * CYCLE_H
            # oasis raid itself: reward saturates with animals; troops mainly must win -> treat as flat in n
            return lambda n, rew=rew: rew if n > 0 else 0.0
        stock_cap, prod, last_t = dead_params(row["xy"], hist, targets.get(row["xy"]))
        rt = round_trip_hours(row["dist"], v.tribe, {u: 1}, artifact=v.artifact_factor, ts_level=v.tournament_level, world_speed=v.world_speed)
        gap_h = CYCLE_H  # steady 11-min cadence between visits
        avail = min(stock_cap, prod * gap_h) if last_t else min(stock_cap, max(prod * gap_h, 50.0))
        row["avail"] = avail
        row["prod"] = prod
        row["rt"] = rt
        return lambda n, c=c, avail=avail: min(n * c, avail) if n > 0 else 0.0

    def score(v, rows_alloc):
        tot = 0.0
        for row, n in rows_alloc:
            if n <= 0:
                continue
            f = row["_f"]
            fixed = row["cur"] if row["oasis"] else {row["unit"]: n}
            rt = round_trip_hours(row["dist"], v.tribe, fixed, artifact=v.artifact_factor, ts_level=v.tournament_level, world_speed=v.world_speed)
            waves_per_h = 1.0 / CYCLE_H  # Start all every 11 min
            tot += f(n) * waves_per_h
        return tot

    results = {}
    for vid, rows in cands.items():
        v = villages[vid]
        for row in rows.values():
            row["_f"] = value_fn(v, row)
        # budget: steady-state troops per unit = total owned minus clearing reserve (same as planner)
        budget = v.steady_budget()

        # A
        allocA = []
        vp = planA.villages.get(vid)
        if vp:
            for pl in vp.lists:
                if not pl.active:
                    continue
                for r in pl.rows:
                    if r.xy in rows:
                        n = sum(r.troops.values())
                        allocA.append((rows[r.xy], n))

        # B: marginal gain greedy
        alloc = {xy: 0 for xy in rows}
        used = {u: 0 for u in budget}
        while True:
            best = None
            for xy, row in rows.items():
                if row["oasis"] and not row["clearing_ok"]:
                    continue
                u = row["unit"]
                cur = alloc[xy]
                if row["oasis"]:
                    # Peter 17:22: open or close an oasis with its existing fixed composition.
                    if cur > 0 or not row["cur"]:
                        continue
                    rt = round_trip_hours(row["dist"], v.tribe, row["cur"], artifact=v.artifact_factor,
                                          ts_level=v.tournament_level, world_speed=v.world_speed)
                    waves = max(1, math.ceil(rt / CYCLE_H))
                    need = {unit: n * waves for unit, n in row["cur"].items()}
                    if any(used.get(unit, 0) + n > budget.get(unit, 0) for unit, n in need.items()):
                        continue
                    step = sum(row["cur"].values())
                    gain = row["_f"](step)
                    mg = gain / max(1e-9, step * rt)
                    if gain > 0 and (best is None or mg > best[0]):
                        best = (mg, xy, step, waves, u)
                    continue
                step = max(1, attack_floor(v.tribe, u)) if cur == 0 else 1
                if cur == 0 and step < attack_floor(v.tribe, u):
                    step = attack_floor(v.tribe, u)
                rt = round_trip_hours(row["dist"], v.tribe, {u: 1}, artifact=v.artifact_factor, ts_level=v.tournament_level, world_speed=v.world_speed)
                waves = max(1, math.ceil(rt / CYCLE_H))
                if used.get(u, 0) + step * waves > budget.get(u, 0):
                    continue
                gain = row["_f"](cur + step) - row["_f"](cur)
                mg = gain / max(1e-9, step * rt)
                if gain > 0 and (best is None or mg > best[0]):
                    best = (mg, xy, step, waves, u)
            if best is None:
                break
            _, xy, step, waves, u = best
            alloc[xy] += step
            if rows[xy]["oasis"]:
                for unit, n in rows[xy]["cur"].items():
                    used[unit] = used.get(unit, 0) + n * waves
            else:
                used[u] = used.get(u, 0) + step * waves
        allocB = [(rows[xy], n) for xy, n in alloc.items()]

        def summ(al):
            return {
                "res_hr": round(score(v, al)),
                "open_rows": sum(1 for _, n in al if n > 0),
                "open_oasis": sum(1 for r, n in al if n > 0 and r["oasis"]),
                "troops_on_rows": sum(n for _, n in al),
            }
        tgt = "-136|-31"
        results[v.name] = {
            "A_current_v2": summ(allocA),
            "B_marginal": summ(allocB),
            "A_target_-136|-31": [n for r, n in allocA if r["xy"] == tgt] or None,
            "B_target_-136|-31": alloc.get(tgt),
            "B_top_rows": sorted(
                [(xy, n, round(rows[xy]["dist"], 1), rows[xy]["oasis"]) for xy, n in alloc.items() if n > 0],
                key=lambda x: -x[1])[:5],
        }
    totA = sum(r["A_current_v2"]["res_hr"] for r in results.values())
    totB = sum(r["B_marginal"]["res_hr"] for r in results.values())
    print(json.dumps({"structure": meta, "per_village": results, "total_A": totA, "total_B": totB}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
