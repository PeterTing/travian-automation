"""Real map.sql + oasis_cache.sqlite3 competitor inference and multi-player oasis competition model.

Identifies real nearby players around our oasis-farming villages (08, 09-3C, 07-1C, 11-Teuton-2C),
estimates their oasis raiding activity from population, village count, distance, tribe, and
observed empty-oasis ratio in oasis_cache.sqlite3, and simulates competing oasis raids.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from travian.sim.mechanics import torus_distance

# Tribe oasis-raiding speed propensity (Hun=7 & Gaul=3 are fastest oasis raiders)
TRIBE_RAID_PROPENSITY: dict[int, float] = {
    7: 1.35,  # Hun (Steppe Rider speed 16)
    3: 1.25,  # Gaul (Theutates Thunder speed 19)
    2: 1.15,  # Teuton (Clubswinger / TK)
    1: 0.95,  # Roman (EI speed 14)
    6: 0.90,  # Egyptian
    8: 0.85,  # Spartan
}


@dataclass
class CompetitorAgent:
    player_id: int
    player_name: str
    alliance_name: str
    tribe_id: int
    village_x: int
    village_y: int
    population: int
    village_count: int
    radius: float = 20.0
    interval_s: float = 900.0
    next_raid_at: float = 0.0
    inferred_score: float = 0.0
    raids_completed: int = 0
    animals_stolen: int = 0


def infer_competitors_from_map(
    villages_map: list[dict[str, Any]],
    our_oasis_villages: list[tuple[int, int, int]],  # [(vid, x, y), ...]
    *,
    our_player_id: int = 1632,
    max_distance: float = 20.0,
    min_population: int = 800,
    max_competitors_per_cluster: int = 5,
    oasis_empty_ratio: float = 0.5,
) -> list[CompetitorAgent]:
    """Infer likely oasis-farming competitors from real map.sql village_snapshots."""
    by_player: dict[int, dict[str, Any]] = {}
    for row in villages_map:
        pid = int(row.get("player_id") or 0)
        if pid <= 1 or pid == our_player_id:
            continue
        vx, vy = int(row["x"]), int(row["y"])
        best_dist = min(torus_distance(vx, vy, ox, oy) for _, ox, oy in our_oasis_villages)
        if best_dist > max_distance:
            continue
        pop = int(row.get("population") or 0)
        entry = by_player.setdefault(pid, {
            "player_id": pid,
            "player_name": str(row.get("player_name") or ""),
            "alliance_name": str(row.get("alliance_name") or ""),
            "tribe_id": int(row.get("tribe_id") or 1),
            "total_pop": 0,
            "v_cnt": 0,
            "best_dist": 999.0,
            "best_xy": (vx, vy),
        })
        entry["total_pop"] += pop
        entry["v_cnt"] += 1
        if best_dist < entry["best_dist"]:
            entry["best_dist"] = best_dist
            entry["best_xy"] = (vx, vy)

    agents: list[CompetitorAgent] = []
    for e in by_player.values():
        if e["total_pop"] < min_population:
            continue
        prop = TRIBE_RAID_PROPENSITY.get(e["tribe_id"], 1.0)
        # Heuristic competition score (higher pop, closer, faster tribe -> more frequent raids)
        score = (e["total_pop"] / 1000.0) * prop * (max_distance / max(3.0, e["best_dist"]))
        # Higher empty-oasis ratio in oasis_cache implies faster competitor cadence
        cadence_mult = max(0.5, min(1.5, 1.3 - 0.8 * oasis_empty_ratio))
        interval_s = max(600.0, min(3600.0, (2400.0 / max(0.5, min(4.0, score))) * cadence_mult))
        agents.append(CompetitorAgent(
            player_id=e["player_id"],
            player_name=e["player_name"],
            alliance_name=e["alliance_name"],
            tribe_id=e["tribe_id"],
            village_x=e["best_xy"][0],
            village_y=e["best_xy"][1],
            population=e["total_pop"],
            village_count=e["v_cnt"],
            radius=max_distance,
            interval_s=round(interval_s, 1),
            inferred_score=round(score, 2),
        ))

    agents.sort(key=lambda a: -a.inferred_score)
    return agents[: max_competitors_per_cluster * max(1, len(our_oasis_villages))]


def analyze_oasis_cache(db_path: str | Path) -> dict[str, Any]:
    """Summarize real oasis_cache.sqlite3 observations (empty ratio, animal counts, types)."""
    p = Path(db_path)
    if not p.exists():
        return {"total": 0, "empty": 0, "empty_ratio": 0.5, "by_type": {}, "total_animals": 0}
    con = sqlite3.connect(str(p))
    try:
        rows = con.execute("SELECT x, y, fetched_at, data_json FROM oasis_cache").fetchall()
    finally:
        con.close()
    total = 0
    empty = 0
    total_animals = 0
    by_type: dict[str, int] = {}
    for _x, _y, _at, raw in rows:
        try:
            d = json.loads(raw or "{}")
        except Exception:
            continue
        if d.get("status") != "ok":
            continue
        total += 1
        ot = str(d.get("oasis_type") or "unknown")
        by_type[ot] = by_type.get(ot, 0) + 1
        animals = d.get("animals") or {}
        cnt = sum(int(v or 0) for v in animals.values())
        total_animals += cnt
        if cnt == 0:
            empty += 1
    return {
        "total": total,
        "empty": empty,
        "empty_ratio": round(empty / total, 3) if total else 0.5,
        "avg_animals_per_oasis": round(total_animals / total, 2) if total else 0.0,
        "by_type": by_type,
        "total_animals": total_animals,
    }
