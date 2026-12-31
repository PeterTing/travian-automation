#!/usr/bin/env python3
"""Read-only Step 1 Algorithm Sandbox Simulator for travian-automation v2 rewrite.

Compares 3 Step-1 algorithms on a read-only live snapshot (NO game writes):
  - Variant A (baseline_current_troops): keep current troop counts (with attack<60 floor>=2),
    rank by unified Res/Troop/Hr, split dead vs oasis(brick/iron vs other), distance-cluster.
  - Variant B (carry_matched_greedy): resize dead-farm rows to match empirical/scouted loot
    (downsize wasted carry, upsize full bags within steady cap), rank by Res/Troop/Hr.
  - Variant C (marginal_knapsack_tiered): allocate base floor troops first, then iteratively
    assign surplus troops to highest marginal dRes/(dTroop*Hr) full-bag rows; compact 25-row
    dead-farm efficiency tiers + spatial oasis clusters (brick/iron vs other, <=35/list).
"""
from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

# Standing rules
DISABLED_VILLAGES = {11607}  # 00-1C disabled
ASI_ALLIANCE_ID = 19
CYCLE_SECONDS = 660.0  # 11-minute cycle
MAX_OASIS_PER_LIST = 35
DEAD_TIER_SIZE_A_B = 30
DEAD_TIER_SIZE_C = 25

# Animal warehouse kill rewards (exact standing rule)
ANIMAL_REWARDS = {
    "rat": 40, "spider": 40, "snake": 40, "bat": 40,
    "boar": 80, "wolf": 80,
    "bear": 120, "croc": 120, "crocodile": 120, "tiger": 120, "elephant": 120,
}

# Expected hourly animal respawn value per oasis type when no live animals snapshot exists
OASIS_TYPE_BASE_REWARD_PER_HR = {
    "clay": 140.0, "clay_crop": 180.0, "iron": 140.0, "iron_crop": 180.0,
    "brick_iron": 160.0, "wood": 120.0, "wood_crop": 160.0, "crop": 150.0, "crop50": 220.0,
}

# Unit stats by tribe: {tribe: {unit: (attack, carry, speed)}}
# 1=Roman, 2=Teuton, 3=Gaul, 6=Egyptian, 7=Hun
UNIT_STATS: dict[int, dict[str, tuple[int, int, float]]] = {
    1: {"t1": (40, 50, 6), "t2": (30, 20, 5), "t3": (70, 50, 7), "t4": (0, 0, 16), "t5": (120, 100, 14), "t6": (180, 70, 10)},
    2: {"t1": (40, 60, 7), "t2": (10, 40, 7), "t3": (60, 50, 6), "t4": (0, 0, 9), "t5": (55, 110, 10), "t6": (150, 80, 9)},
    3: {"t1": (15, 35, 7), "t2": (65, 45, 6), "t3": (0, 0, 17), "t4": (90, 75, 19), "t5": (45, 35, 16), "t6": (140, 65, 13)},
    6: {"t1": (10, 15, 7), "t2": (30, 50, 6), "t3": (65, 45, 7), "t4": (0, 0, 16), "t5": (50, 50, 15), "t6": (110, 70, 10)},
    7: {"t1": (35, 50, 6), "t2": (50, 30, 6), "t3": (0, 0, 19), "t4": (120, 75, 16), "t5": (115, 105, 16), "t6": (180, 80, 14)},
    8: {"t1": (40, 50, 6), "t2": (60, 45, 6), "t3": (0, 0, 16), "t4": (110, 75, 16), "t5": (55, 60, 12), "t6": (180, 70, 10)},
}


def unit_stat(tribe: int | None, unit: str) -> tuple[int, int, float]:
    t = UNIT_STATS.get(int(tribe or 1), UNIT_STATS[1])
    return t.get(unit, (60, 50, 10.0))


def attack_floor(tribe: int | None, unit: str) -> int:
    atk, _, _ = unit_stat(tribe, unit)
    return 2 if atk < 60 else 1


def is_brick_iron_oasis(oasis_type: str, list_name: str) -> bool:
    ot = (oasis_type or "").lower()
    if any(k in ot for k in ("clay", "brick", "iron")):
        return True
    if any(k in ot for k in ("wood", "crop")):
        return False
    ln = (list_name or "").lower()
    return any(k in ln for k in ("brick", "iron", "clay"))


def classify_slot_is_oasis(fl_name: str, sl: dict, oasis_meta: dict) -> bool:
    xy = f"{sl.get('x')}|{sl.get('y')}"
    if xy in oasis_meta:
        return True
    nm = (fl_name or "").lower()
    if "oasis" in nm or "brick-iron" in nm or "iron-brick" in nm:
        return True
    tn = (sl.get("target_name") or "").lower()
    return "oasis" in tn or "綠洲" in tn


def round_trip_hours(dist: float, tribe: int | None, troops: dict[str, int]) -> float:
    d = max(1.0, float(dist or 10.0))
    speeds = [unit_stat(tribe, u)[2] for u, n in troops.items() if n > 0]
    spd = min(speeds) if speeds else 10.0
    # Approximate tournament square speedup for dist > 20
    if d > 20.0:
        one_way_h = 20.0 / spd + (d - 20.0) / (spd * 2.2)
    else:
        one_way_h = d / spd
    return max(0.08, 2.0 * one_way_h)


def waves_in_flight(rt_hours: float) -> int:
    return max(1, math.ceil((rt_hours * 3600.0) / CYCLE_SECONDS))


def oasis_expected_reward_per_raid(xy: str, oasis_meta: dict, rt_hours: float) -> float:
    om = oasis_meta.get(xy) or {}
    otype = (om.get("oasis_type") or "").lower()
    base_hr = OASIS_TYPE_BASE_REWARD_PER_HR.get(otype, 140.0)
    animals = om.get("animals") or {}
    if isinstance(animals, dict) and animals:
        snap_val = sum(int(cnt or 0) * ANIMAL_REWARDS.get(str(sp).lower(), 40) for sp, cnt in animals.items())
        # Blend snapshot animal richness with baseline hourly spawn rate
        est_hr = 0.65 * base_hr + 0.35 * min(400.0, snap_val * 0.25)
    else:
        est_hr = base_hr
    return est_hr * (CYCLE_SECONDS / 3600.0)


def dead_farm_expected_loot_per_raid(sl: dict, tgt: dict | None, rstat: dict | None) -> float:
    # Combine empirical 48h avg haul, last haul, and scouted lootable
    vals = []
    if rstat and rstat.get("avg_haul", 0) > 0:
        vals.append(float(rstat["avg_haul"]))
    if sl.get("haul", 0) > 0:
        vals.append(float(sl["haul"]))
    if tgt and tgt.get("lootable", 0) > 0:
        # Per 11-min cycle sustainable yield is roughly 15-25% of standing scouted lootable
        # (or higher if full bag indicates warehouse still full)
        vals.append(float(tgt["lootable"]) * 0.25)
    if not vals:
        return 40.0
    base = max(vals) if (sl.get("booty_max", 0) > 0 and sl.get("haul", 0) >= sl["booty_max"] * 0.95) else (sum(vals) / len(vals))
    # If full bag right now, true available loot is likely >= 1.8x current cap
    if sl.get("booty_max", 0) > 0 and sl.get("haul", 0) >= sl["booty_max"] * 0.95:
        base = max(base, float(sl["booty_max"]) * 1.8)
    return max(20.0, base)


def cluster_oases_by_proximity(rows: list[dict], max_per_list: int = MAX_OASIS_PER_LIST) -> list[list[dict]]:
    """If an oasis category exceeds max_per_list, group nearby oases together by polar angle + distance."""
    if not rows:
        return []
    if len(rows) <= max_per_list:
        return [rows]
    n_clusters = math.ceil(len(rows) / max_per_list)
    # Sort by polar angle around source village so adjacent spatial wedges stay together
    ordered = sorted(rows, key=lambda r: (math.atan2(r["dy"], r["dx"]), r["distance"]))
    clusters: list[list[dict]] = []
    per = math.ceil(len(ordered) / n_clusters)
    for i in range(0, len(ordered), per):
        clusters.append(ordered[i:i + per])
    return clusters


def prepare_rows(snap: dict) -> tuple[dict[int, list[dict]], dict[int, list[dict]]]:
    """Deduplicate live slots per village, separate red/yellow quarantine from clean candidates."""
    villages = {int(k): v for k, v in snap["villages"].items()}
    oasis_meta = snap["oasis_meta"]
    targets = snap["targets"]
    raid_stats = snap["raid_stats"]

    # Deduplicate by (vid, xy), preferring active or higher haul
    seen: dict[tuple[int, str], dict] = {}
    quarantine: dict[int, list[dict]] = defaultdict(list)

    for fl in snap["farm_lists"]:
        vid = int(fl.get("village_id") or 0)
        if not vid or vid in DISABLED_VILLAGES:
            continue
        vmeta = villages.get(vid) or {}
        vx, vy = int(vmeta.get("x") or 0), int(vmeta.get("y") or 0)
        tribe = vmeta.get("tribe")
        fl_name = str(fl.get("name") or "")
        # Skip holding/waiting/pending lists for active raiding pool unless already clean
        is_holding = any(k in fl_name.lower() for k in ("waiting", "pending", "failed", "觀察", "待偵查", "待拆除", "死羊復活"))

        for sl in fl.get("slots") or []:
            x, y = sl.get("x"), sl.get("y")
            if x is None or y is None:
                continue
            xy = f"{x}|{y}"
            tgt = targets.get(xy)
            # Standing rule: NEVER raid ASI
            if tgt and (tgt.get("alliance_id") == ASI_ALLIANCE_ID or str(tgt.get("alliance_name") or "").upper() == "ASI"):
                continue
            is_oasis = classify_slot_is_oasis(fl_name, sl, oasis_meta)
            # Skip holding-list dead farms unless scouted_ready & clean
            if is_holding and not is_oasis:
                continue
            troops = {u: int(n) for u, n in (sl.get("troops") or {}).items() if int(n or 0) > 0}
            if not troops:
                # Default to village's most abundant raid unit
                tot = vmeta.get("total") or {}
                best_u = max(
                    [u for u in ("t1", "t2", "t3", "t4", "t5", "t6") if int(tot.get(u, 0)) > 0 and unit_stat(tribe, u)[1] > 0],
                    key=lambda u: int(tot.get(u, 0)),
                    default="t5",
                )
                troops = {best_u: attack_floor(tribe, best_u)}
            # Enforce attack<60 min 2
            troops = {u: max(n, attack_floor(tribe, u)) for u, n in troops.items()}

            dist = float(sl.get("distance") or math.hypot(int(x) - vx, int(y) - vy) or 10.0)
            rt_h = round_trip_hours(dist, tribe, troops)
            otype = (oasis_meta.get(xy) or {}).get("oasis_type", "")
            rstat = raid_stats.get(xy)
            if is_oasis:
                exp_res = oasis_expected_reward_per_raid(xy, oasis_meta, rt_h)
                oasis_kind = "brick_iron" if is_brick_iron_oasis(otype, fl_name) else "other"
            else:
                exp_res = dead_farm_expected_loot_per_raid(sl, tgt, rstat)
                oasis_kind = None

            carry = sum(n * unit_stat(tribe, u)[1] for u, n in troops.items())
            tot_tr = sum(troops.values())
            eff_res = exp_res if is_oasis else min(carry, exp_res)
            eff = eff_res / max(1e-6, tot_tr * rt_h)

            item = {
                "vid": vid,
                "tribe": tribe,
                "xy": xy,
                "x": int(x), "y": int(y),
                "dx": int(x) - vx, "dy": int(y) - vy,
                "distance": dist,
                "is_oasis": is_oasis,
                "oasis_kind": oasis_kind,
                "is_natars": bool(tgt and tgt.get("is_natars")),
                "troops": troops,
                "orig_troops": dict(troops),
                "rt_h": rt_h,
                "waves": waves_in_flight(rt_h),
                "exp_res": exp_res,
                "haul": int(sl.get("haul") or 0),
                "booty_max": int(sl.get("booty_max") or 0),
                "icon": sl.get("icon"),
                "active": bool(sl.get("active")),
                "eff": eff,
            }

            # Step 1 rule: red (3) / yellow (2) sword rows go into deactivated quarantine lists
            # sorted by previous raid efficiency (handled in Step 4).
            if sl.get("icon") in (2, 3):
                quarantine[vid].append(item)
                continue

            key = (vid, xy)
            if key not in seen or (item["active"] and not seen[key]["active"]) or item["eff"] > seen[key]["eff"]:
                seen[key] = item

    by_vid: dict[int, list[dict]] = defaultdict(list)
    for item in seen.values():
        by_vid[item["vid"]].append(item)
    return by_vid, quarantine


def simulate_variant(snap: dict, by_vid: dict[int, list[dict]], quarantine: dict[int, list[dict]], variant: str) -> dict:
    villages = {int(k): v for k, v in snap["villages"].items()}
    total_res_hr = 0.0
    oasis_res_hr = 0.0
    dead_res_hr = 0.0
    open_oasis = 0
    open_dead = 0
    closed_oasis = 0
    closed_dead = 0
    troops_used_steady = 0
    troops_owned_raid = 0
    village_layouts: dict[int, dict] = {}

    for vid in sorted(by_vid.keys()):
        vmeta = villages.get(vid) or {}
        tribe = vmeta.get("tribe")
        total = {u: int(n) for u, n in (vmeta.get("total") or {}).items() if int(n or 0) > 0}
        home = {u: int(n) for u, n in (vmeta.get("home") or {}).items() if int(n or 0) > 0}
        # Only count raidable units (carry > 0)
        raid_units = {u: n for u, n in total.items() if unit_stat(tribe, u)[1] > 0}
        troops_owned_raid += sum(raid_units.values())

        rows = [dict(r, troops=dict(r["orig_troops"])) for r in by_vid[vid]]

        # Step 1a: Troop sizing per variant
        if variant == "B_carry_matched":
            for r in rows:
                if r["is_oasis"]:
                    continue
                u = next(iter(r["troops"]))
                _, carry_u, _ = unit_stat(tribe, u)
                fl = attack_floor(tribe, u)
                if carry_u > 0:
                    target_n = math.ceil(r["exp_res"] / carry_u)
                    # Cap single row at 25% of village steady capacity for that unit
                    max_row = max(fl, int(total.get(u, 0) * 0.25) // max(1, r["waves"]))
                    r["troops"] = {u: max(fl, min(target_n, max_row))}
        elif variant == "C_marginal_knapsack":
            # Start dead-farm rows at floor / conservative base (100% of avg non-full haul, or floor)
            for r in rows:
                if r["is_oasis"]:
                    continue
                u = next(iter(r["troops"]))
                _, carry_u, _ = unit_stat(tribe, u)
                fl = attack_floor(tribe, u)
                if carry_u > 0:
                    base_loot = min(r["exp_res"], max(float(r["haul"]), carry_u * fl))
                    r["troops"] = {u: max(fl, math.ceil(base_loot * 0.7 / carry_u))}

        elif variant == "D_unit_aware_knapsack":
            # Assign every dead-farm row to the village's highest-capacity available raid unit
            # (by home * carry, e.g. Roman 16572 -> t5 instead of scarce t3; 21-2C -> t6),
            # starting at attack_floor so tiers never deadlock on 1 scarce unit, then let the
            # concave marginal-return knapsack scale rich rows up to their optimal carry.
            avail_units = sorted(
                [u for u in ("t1", "t2", "t3", "t4", "t5", "t6")
                 if total.get(u, 0) >= 10 and home.get(u, 0) >= 2 and unit_stat(tribe, u)[1] > 0],
                key=lambda u: -(min(home.get(u, 0), 2000) * unit_stat(tribe, u)[1] * unit_stat(tribe, u)[2]),
            )
            primary_u = avail_units[0] if avail_units else None
            for r in rows:
                if r["is_oasis"]:
                    continue
                u = primary_u or next(iter(r["troops"]))
                fl = attack_floor(tribe, u)
                r["troops"] = {u: fl}

        # Recompute efficiency for all rows
        for r in rows:
            tot_tr = sum(r["troops"].values())
            carry = sum(n * unit_stat(tribe, u)[1] for u, n in r["troops"].items())
            r["rt_h"] = round_trip_hours(r["distance"], tribe, r["troops"])
            r["waves"] = waves_in_flight(r["rt_h"])
            r["eff_res_per_raid"] = r["exp_res"] if r["is_oasis"] else min(carry, r["exp_res"])
            r["eff"] = r["eff_res_per_raid"] / max(1e-6, tot_tr * r["rt_h"])

        # Step 1b: Group into separate lists (dead vs oasis brick/iron vs oasis other)
        dead_rows = sorted([r for r in rows if not r["is_oasis"]], key=lambda r: -r["eff"])
        bi_oases = [r for r in rows if r["is_oasis"] and r["oasis_kind"] == "brick_iron"]
        oth_oases = [r for r in rows if r["is_oasis"] and r["oasis_kind"] != "brick_iron"]

        tier_sz = DEAD_TIER_SIZE_C if variant in ("C_marginal_knapsack", "D_unit_aware_knapsack") else DEAD_TIER_SIZE_A_B
        dead_lists = [dead_rows[i:i + tier_sz] for i in range(0, len(dead_rows), tier_sz)]
        bi_lists = cluster_oases_by_proximity(bi_oases, MAX_OASIS_PER_LIST)
        oth_lists = cluster_oases_by_proximity(oth_oases, MAX_OASIS_PER_LIST)

        # Unified efficiency ranking across whole dead-farm lists and individual oasis rows
        rem_steady = dict(total)
        rem_round = dict(home) if home else dict(total)

        items_to_rank: list[tuple[float, str, Any]] = []
        for idx, dl in enumerate(dead_lists):
            avg_eff = sum(r["eff"] for r in dl) / max(1, len(dl))
            items_to_rank.append((avg_eff, "dead_list", (idx, dl)))
        for r in bi_oases + oth_oases:
            items_to_rank.append((r["eff"], "oasis_row", r))
        items_to_rank.sort(key=lambda x: -x[0])

        opened_dead_idx: set[int] = set()
        opened_oasis_xy: set[str] = set()

        for _eff, kind, payload in items_to_rank:
            if kind == "dead_list":
                idx, dl = payload
                need_s: dict[str, int] = defaultdict(int)
                need_r: dict[str, int] = defaultdict(int)
                for r in dl:
                    for u, n in r["troops"].items():
                        need_s[u] += n * r["waves"]
                        need_r[u] += n
                if all(rem_steady.get(u, 0) >= n for u, n in need_s.items()) and all(rem_round.get(u, 0) >= n for u, n in need_r.items()):
                    for u, n in need_s.items():
                        rem_steady[u] -= n
                    for u, n in need_r.items():
                        rem_round[u] -= n
                    opened_dead_idx.add(idx)
            else:
                r = payload
                need_s = {u: n * r["waves"] for u, n in r["troops"].items()}
                need_r = r["troops"]
                if all(rem_steady.get(u, 0) >= n for u, n in need_s.items()) and all(rem_round.get(u, 0) >= n for u, n in need_r.items()):
                    for u, n in need_s.items():
                        rem_steady[u] -= n
                    for u, n in need_r.items():
                        rem_round[u] -= n
                    opened_oasis_xy.add(r["xy"])

        # Variant C Phase 2: Concave marginal-return knapsack allocation of remaining surplus to open dead rows
        if variant in ("C_marginal_knapsack", "D_unit_aware_knapsack"):
            open_dead_rows = [r for idx in sorted(opened_dead_idx) for r in dead_lists[idx]]
            while True:
                best_gain = 0.0
                best_r = None
                best_u = None
                best_add = 0
                for r in open_dead_rows:
                    u = next(iter(r["troops"]))
                    _, carry_u, _ = unit_stat(tribe, u)
                    cur_n = r["troops"][u]
                    cur_cap = cur_n * carry_u
                    if cur_cap >= r["exp_res"] or carry_u <= 0:
                        continue
                    want_add = math.ceil((r["exp_res"] - cur_cap) / carry_u)
                    max_add = min(want_add, rem_round.get(u, 0), rem_steady.get(u, 0) // max(1, r["waves"]))
                    if max_add <= 0:
                        continue
                    # Allocate in steps of min(max_add, max(2, cur_n))
                    step = min(max_add, max(2, cur_n))
                    d_res = min(r["exp_res"], (cur_n + step) * carry_u) - min(r["exp_res"], cur_cap)
                    mg = d_res / max(1e-6, step * r["rt_h"])
                    if mg > best_gain:
                        best_gain = mg
                        best_r = r
                        best_u = u
                        best_add = step
                if best_r is None or best_gain <= 0:
                    break
                best_r["troops"][best_u] += best_add
                rem_round[best_u] -= best_add
                rem_steady[best_u] -= best_add * best_r["waves"]
                carry = sum(n * unit_stat(tribe, u)[1] for u, n in best_r["troops"].items())
                best_r["eff_res_per_raid"] = min(carry, best_r["exp_res"])

        # Tally village metrics
        v_res_hr = 0.0
        for idx, dl in enumerate(dead_lists):
            if idx in opened_dead_idx:
                open_dead += len(dl)
                for r in dl:
                    hr = r["eff_res_per_raid"] * (3600.0 / CYCLE_SECONDS)
                    dead_res_hr += hr
                    v_res_hr += hr
            else:
                closed_dead += len(dl)
        for r in bi_oases + oth_oases:
            if r["xy"] in opened_oasis_xy:
                open_oasis += 1
                hr = r["eff_res_per_raid"] * (3600.0 / CYCLE_SECONDS)
                oasis_res_hr += hr
                v_res_hr += hr
            else:
                closed_oasis += 1
        total_res_hr += v_res_hr
        used_v = sum(total.get(u, 0) - rem_steady.get(u, 0) for u in raid_units)
        troops_used_steady += used_v

        q_rows = quarantine.get(vid) or []
        q_red = [r for r in q_rows if r["icon"] == 3]
        q_yel = [r for r in q_rows if r["icon"] == 2]

        village_layouts[vid] = {
            "name": vmeta.get("name") or str(vid),
            "res_hr": round(v_res_hr),
            "util_pct": round(100.0 * used_v / max(1, sum(raid_units.values())), 1),
            "dead_lists": [(f"dead-t{i+1}", len(dl), "OPEN" if i in opened_dead_idx else "CLOSED") for i, dl in enumerate(dead_lists)],
            "oasis_bi_lists": [(f"oasis-brick-iron-{i+1}", sum(1 for r in cl if r["xy"] in opened_oasis_xy), len(cl)) for i, cl in enumerate(bi_lists)],
            "oasis_other_lists": [(f"oasis-other-{i+1}", sum(1 for r in cl if r["xy"] in opened_oasis_xy), len(cl)) for i, cl in enumerate(oth_lists)],
            "quarantine_red": len(q_red),
            "quarantine_yellow": len(q_yel),
        }

    return {
        "variant": variant,
        "total_res_hr": round(total_res_hr),
        "dead_res_hr": round(dead_res_hr),
        "oasis_res_hr": round(oasis_res_hr),
        "open_oasis": open_oasis,
        "closed_oasis": closed_oasis,
        "open_dead": open_dead,
        "closed_dead": closed_dead,
        "troop_util_pct": round(100.0 * troops_used_steady / max(1, troops_owned_raid), 1),
        "villages": village_layouts,
    }



def count_step5_buckets(snap: dict) -> dict[str, int]:
    """Count current targets falling into each Step 5 list bucket (read-only)."""
    on_lists: set[str] = set()
    for fl in snap["farm_lists"]:
        for sl in fl.get("slots") or []:
            if sl.get("x") is not None and sl.get("y") is not None:
                on_lists.add(f"{sl['x']}|{sl['y']}")
    counts = {
        "on_existing_lists_dead": 0,
        "待偵測 (eligible_not_on_any_list)": 0,
        "偵查失敗 (scout_failed_or_died)": 0,
        "demolish_no_troops (wall_or_res_no_def)": 0,
        "城內有兵力、無城牆無行宮": 0,
        "城內有兵力、有城牆無行宮": 0,
        "城內有兵力、無城牆有行宮": 0,
        "城內有兵力、有城牆有行宮": 0,
    }
    for xy, t in snap["targets"].items():
        if t.get("alliance_id") == ASI_ALLIANCE_ID or str(t.get("alliance_name") or "").upper() == "ASI":
            continue
        state = str(t.get("state") or "")
        fr = str(t.get("fail_reason") or "").lower()
        has_def = t.get("has_def")
        wall = int(t.get("wall") or 0)
        res_pal = int(t.get("res") or 0) + int(t.get("pal") or 0)
        if xy in on_lists:
            counts["on_existing_lists_dead"] += 1
        elif state in ("candidate", "scout_def_queued", "scout_res_queued"):
            counts["待偵測 (eligible_not_on_any_list)"] += 1
        if "scout_loss" in fr or "scout_fail" in fr or "scout_died" in fr:
            counts["偵查失敗 (scout_failed_or_died)"] += 1
        elif has_def == 1:
            if wall == 0 and res_pal == 0:
                counts["城內有兵力、無城牆無行宮"] += 1
            elif wall > 0 and res_pal == 0:
                counts["城內有兵力、有城牆無行宮"] += 1
            elif wall == 0 and res_pal > 0:
                counts["城內有兵力、無城牆有行宮"] += 1
            else:
                counts["城內有兵力、有城牆有行宮"] += 1
        elif has_def == 0 and (wall > 0 or res_pal > 0):
            counts["demolish_no_troops (wall_or_res_no_def)"] += 1
    return counts


def main() -> int:
    snap_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/v2_live_snapshot.json")
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    by_vid, quarantine = prepare_rows(snap)
    results = [
        simulate_variant(snap, by_vid, quarantine, v)
        for v in ("A_baseline_current", "B_carry_matched", "C_marginal_knapsack", "D_unit_aware_knapsack")
    ]
    print("=== VARIANT COMPARISON (READ-ONLY LIVE SNAPSHOT) ===")
    for r in results:
        print(
            f"{r['variant']:22s} | res/hr={r['total_res_hr']:>9,d} (dead={r['dead_res_hr']:>8,d}, oasis={r['oasis_res_hr']:>7,d}) "
            f"| open_oasis={r['open_oasis']:3d}/{r['open_oasis']+r['closed_oasis']:3d} "
            f"| open_dead={r['open_dead']:3d}/{r['open_dead']+r['closed_dead']:3d} "
            f"| troop_util={r['troop_util_pct']:5.1f}%"
        )
    best = max(results, key=lambda x: x["total_res_hr"])
    print(f"\n=== RECOMMENDED VARIANT ({best['variant']}) PROPOSED LAYOUT PER VILLAGE ===")
    for vid, v in best["villages"].items():
        print(f"Village {vid} ({v['name']}) | est={v['res_hr']:,d} res/hr | troop_util={v['util_pct']}%")
        print(f"  Dead lists:        {v['dead_lists']}")
        print(f"  Oasis Brick/Iron:  {v['oasis_bi_lists']}")
        print(f"  Oasis Other:       {v['oasis_other_lists']}")
        print(f"  Quarantine (Step4): red={v['quarantine_red']}, yellow={v['quarantine_yellow']}")
    print("\n=== STEP 5 BUCKET COUNTS (READ-ONLY LIVE SNAPSHOT) ===")
    for k, v in count_step5_buckets(snap).items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
