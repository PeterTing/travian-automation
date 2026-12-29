"""Crop-upkeep efficiency floor, multi-village infantry/cavalry allocator, and scout village selector.

Protects oasis steady-state troop reserves completely by operating strictly on
per-village surplus troops.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

from travian.modules.dead_farm_combat import (
    is_raiding_unit,
    raiding_unit_score,
    DEFAULT_MAX_EXPECTED_LOSS,
    TRIBE_UNITS,
    get_unit_stats,
    scout_unit_for_tribe,
    min_troops_for_unit,
    solve_min_zero_loss_troops,
)
from travian.modules.dead_farm_map import RaidMetrics, toroidal_distance
from travian.modules.dead_farm_scout import STATE_ACTIVE, STATE_SCOUTED_READY


def parse_csv_tokens(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Parse comma-separated identifiers (e.g. village names or IDs) cleanly."""
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        tok = str(item).strip()
        if not tok:
            continue
        key = tok.lower()
        if key not in seen:
            seen.add(key)
            out.append(tok)
    return out


def round_trip_hours(
    distance: float,
    unit_speed: float,
    *,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    tournament_square_level: int = 0,
) -> float:
    """Round-trip travel time in hours (T4.6 Tournament Square applies beyond 20 fields)."""
    dist = max(0.0, float(distance))
    if dist <= 0.0:
        return 0.0
    base_speed = max(1e-6, float(unit_speed) * max(0.1, float(world_speed)) * max(0.1, float(troop_speed_multiplier)))
    ts_lvl = max(0, min(20, int(tournament_square_level or 0)))
    if dist <= 20.0 or ts_lvl == 0:
        one_way = dist / base_speed
    else:
        ts_speed = base_speed * (1.0 + 0.20 * ts_lvl)
        one_way = (20.0 / base_speed) + ((dist - 20.0) / ts_speed)
    return 2.0 * one_way


def compute_surplus_troops(
    home_troops: dict[str, int],
    oasis_reserved_troops: dict[str, int] | None = None,
) -> dict[str, int]:
    """Return troops available for dead farms after strictly protecting oasis reserves."""
    reserved = oasis_reserved_troops or {}
    surplus: dict[str, int] = {}
    for unit, count in home_troops.items():
        avail = max(0, int(count or 0) - max(0, int(reserved.get(unit, 0) or 0)))
        if avail > 0:
            surplus[str(unit)] = avail
    return surplus


@dataclass(frozen=True)
class VillageSupply:
    village_id: int
    name: str
    x: int
    y: int
    tribe: int
    available_troops: dict[str, int] = field(default_factory=dict)
    smithy_levels: dict[str, int] = field(default_factory=dict)
    tournament_square: int = 0
    population: float = 100.0
    # Units the village owns in total (home + away), used to match raiding unit choice.
    roster_troops: dict[str, int] = field(default_factory=dict)


def _village_token_match_score(village: VillageSupply, token: str) -> int:
    """Score how well a village matches a selector token (2=exact, 1=prefix boundary, 0=none)."""
    tok = str(token or "").strip().lower()
    if not tok:
        return 0
    vid_str = str(village.village_id).strip().lower()
    name_str = str(village.name or "").strip().lower()
    if tok == vid_str or tok == name_str:
        return 2
    if name_str.startswith(tok) and len(name_str) > len(tok) and not name_str[len(tok)].isalnum():
        return 1
    return 0


def village_matches_selector(village: VillageSupply, selectors: list[str]) -> bool:
    """Check if a village matches any configured selector by village_id, exact name, or prefix token."""
    if not selectors:
        return True
    return any(_village_token_match_score(village, sel) > 0 for sel in selectors)


def select_scout_village(
    target_x: int,
    target_y: int,
    villages: list[VillageSupply],
    *,
    configured_scout_villages: str | list[str] | tuple[str, ...] = "",
    map_radius: int = 200,
) -> tuple[VillageSupply, str] | None:
    """Select the nearest eligible village with available scouts.

    When configured_scout_villages is non-empty (e.g. "12" or "12,08"), ONLY
    villages matching by village_id or village name are eligible — unconfigured
    villages are never used even if they happen to have scouts.
    When configured_scout_villages is empty, falls back to any village that has
    at least 1 scout available.
    """
    selectors = parse_csv_tokens(configured_scout_villages)
    best: tuple[float, int, VillageSupply, str] | None = None

    for village in villages:
        if selectors and not village_matches_selector(village, selectors):
            continue
        scout_unit = scout_unit_for_tribe(village.tribe)
        if not scout_unit:
            continue
        if int(village.available_troops.get(scout_unit, 0) or 0) < 1:
            continue
        dist = toroidal_distance(village.x, village.y, target_x, target_y, map_radius=map_radius)
        cand = (dist, village.village_id, village, scout_unit)
        if best is None or (cand[0], cand[1]) < (best[0], best[1]):
            best = cand

    if best is None:
        return None
    return best[2], best[3]


def is_target_excluded(
    target: dict,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    excluded_players: str | list[str] | tuple[str, ...] | set[str] | None = None,
) -> bool:
    """Return True if target matches any excluded alliance (name/tag/id) or player (name/id)."""
    excl_a = {tok.lower() for tok in parse_csv_tokens(excluded_alliances)}
    excl_p = {tok.lower() for tok in parse_csv_tokens(excluded_players)}
    if excl_a:
        aname = str(target.get("alliance_name") or target.get("alliance") or "").strip().lower()
        aid = str(target.get("alliance_id") or "").strip().lower()
        if (aname and aname in excl_a) or (aid and aid in excl_a):
            return True
    if excl_p:
        pname = str(target.get("player_name") or target.get("player") or "").strip().lower()
        pid = str(target.get("player_id") or "").strip().lower()
        if (pname and pname in excl_p) or (pid and pid in excl_p):
            return True
    return False


def estimate_raw_haul(
    target: dict,
    raid_metrics: RaidMetrics | None = None,
    *,
    min_history_raids: int = 3,
    scout_capture_ratio: float = 0.5,
) -> tuple[float, str]:
    """Estimate expected per-wave haul before carry-capacity capping.

    Prefers 24h rolling avg_haul from raid_history once sufficient raids exist;
    otherwise uses a conservative fraction of Stage-2 scouted resources.
    """
    if raid_metrics is not None and raid_metrics.raid_count >= min_history_raids:
        # Steady state = median of the raids AFTER the first one. The first raid drains the
        # stockpile accumulated while the village was idle and must not inflate later waves.
        steady = getattr(raid_metrics, "steady_haul", None)
        if steady is None and raid_metrics.raid_count >= 2 and raid_metrics.last_raid_haul is not None:
            steady = float(raid_metrics.last_raid_haul)
        if steady is not None:
            if float(steady) > 0.0:
                # When recent green raids consistently hit capacity, steady_haul is right-censored
                # by carry capacity. Step up meaningfully (2.0x on >=4 straight full bags, else 1.5x)
                # so proven full rows do not stall behind the marginal crop test.
                recent_streak = int(getattr(raid_metrics, "recent_full_streak", 0) or 0)
                recent_avg_fill = getattr(raid_metrics, "recent_avg_fill_ratio", None)
                last_fill = getattr(raid_metrics, "last_raid_fill_ratio", None)
                _last_sword = str(getattr(raid_metrics, "last_raid_sword", "") or "").strip().lower()
                _safe_to_upsize = (
                    not bool(getattr(raid_metrics, "any_red_or_yellow", False))
                    or (_last_sword == "green" and recent_streak >= 2)
                )
                is_full_capped = (
                    _safe_to_upsize
                    and (
                        recent_streak >= 2
                        or (
                            last_fill is not None
                            and float(last_fill) >= 0.95
                            and recent_avg_fill is not None
                            and float(recent_avg_fill) >= 0.80
                        )
                        or (
                            raid_metrics.raid_count >= 3
                            and recent_avg_fill is not None
                            and float(recent_avg_fill) >= 0.90
                        )
                    )
                )
                if is_full_capped:
                    last_haul_v = float(getattr(raid_metrics, "last_raid_haul", 0.0) or 0.0)
                    last_cap_v = float(getattr(raid_metrics, "last_raid_capacity", 0.0) or 0.0)
                    is_last_full = last_fill is not None and float(last_fill) >= 0.95
                    base = max(
                        float(steady),
                        last_haul_v if is_last_full else 0.0,
                        last_cap_v if is_last_full else 0.0,
                    )
                    if recent_streak >= 6:
                        mult = 3.0
                    elif recent_streak >= 4 or (
                        raid_metrics.raid_count >= 5
                        and recent_streak == 0
                        and recent_avg_fill is not None
                        and float(recent_avg_fill) >= 0.95
                    ):
                        mult = 2.0 if recent_streak == 0 else 2.5
                    else:
                        mult = 2.0
                    upsized = base * mult
                    if recent_streak >= 1 or is_last_full:
                        scouted_loot = float(target.get("scouted_resources") or 0.0)
                        if scouted_loot <= 0.0 and target.get("resources_json"):
                            try:
                                rdata_u = json.loads(str(target["resources_json"]))
                                if isinstance(rdata_u, dict):
                                    if rdata_u.get("lootable") is not None:
                                        scouted_loot = max(0.0, float(rdata_u.get("lootable") or 0.0))
                                    else:
                                        scouted_loot = float(
                                            rdata_u.get("total")
                                            or sum(float(rdata_u.get(k) or 0.0) for k in ("wood", "clay", "iron", "crop"))
                                        )
                            except Exception:
                                scouted_loot = 0.0
                        if scouted_loot > upsized:
                            if recent_streak >= 6:
                                cap = max(base * 8.0, min(scouted_loot * 0.15, 2400.0))
                            elif recent_streak >= 4:
                                cap = max(base * 4.0, min(scouted_loot * 0.10, 1500.0))
                            else:
                                cap = base * 4.0
                            upsized = max(upsized, min(scouted_loot * 0.5, cap))
                    return round(upsized, 2), "raid_history_full_upsize"
                return float(steady), "raid_history_steady"
            # Do not condemn a target to infinite waiting limbo after only 2 raids where the
            # first hauled loot and only the second returned 0 (e.g. [8, 0]).
            if (
                raid_metrics.raid_count == 2
                and float(raid_metrics.avg_haul) > 0.0
                and not bool(getattr(raid_metrics, "any_red_or_yellow", False))
            ):
                return float(raid_metrics.avg_haul), "raid_history_shrink"
            _last_haul = float(getattr(raid_metrics, "last_raid_haul", 0.0) or 0.0)
            _last_sword = str(getattr(raid_metrics, "last_raid_sword", "") or "").strip().lower()
            if _last_haul > 0.0 and _last_sword not in ("red", "yellow"):
                return _last_haul, "raid_history_latest_positive"
            _last_scout = float(target.get("last_scout_at") or 0.0)
            _last_raid = float(getattr(raid_metrics, "last_raid_at", 0.0) or 0.0)
            if not (_last_scout > 0.0 and _last_scout > _last_raid):
                return 0.0, "raid_history_zero"
        elif raid_metrics.avg_haul > 0.0:
            return float(raid_metrics.avg_haul), "raid_history_24h"
        else:
            _last_scout = float(target.get("last_scout_at") or 0.0)
            _last_raid = float(getattr(raid_metrics, "last_raid_at", 0.0) or 0.0)
            if not (_last_scout > 0.0 and _last_scout > _last_raid):
                return 0.0, "raid_history_zero"

    scouted = float(target.get("scouted_resources") or 0.0)
    if scouted <= 0.0 and target.get("resources_json"):
        try:
            rdata = json.loads(str(target["resources_json"]))
            if isinstance(rdata, dict):
                if rdata.get("lootable") is not None:
                    scouted = max(0.0, float(rdata.get("lootable") or 0.0))
                else:
                    scouted = float(
                        rdata.get("total")
                        or sum(float(rdata.get(k) or 0.0) for k in ("wood", "clay", "iron", "crop"))
                    )
        except Exception:
            scouted = 0.0
    scout_est = scouted * max(0.05, min(1.0, float(scout_capture_ratio))) if scouted > 0.0 else 0.0

    # Fast-shrink: even after 1-2 raids, if actual haul is far below scout_est, shrink immediately
    # (unless a fresh scout report arrived AFTER the last raid).
    _fresh_scout_after_raid = (
        raid_metrics is not None
        and float(target.get("last_scout_at") or 0.0) > 0.0
        and float(target.get("last_scout_at") or 0.0) > float(getattr(raid_metrics, "last_raid_at", 0.0) or 0.0)
    )
    if (
        raid_metrics is not None
        and not _fresh_scout_after_raid
        and raid_metrics.raid_count >= 1
        and raid_metrics.avg_haul > 0.0
        and (scout_est <= 0.0 or float(raid_metrics.avg_haul) < scout_est)
    ):
        return float(raid_metrics.avg_haul), "raid_history_shrink"

    if scout_est > 0.0:
        return scout_est, "scout_estimate"
    return 0.0, "none"


@dataclass(frozen=True)
class DeadFarmOption:
    target_village_id: int
    target_x: int
    target_y: int
    source_village_id: int
    source_village_name: str
    tribe: int
    unit: str
    category: str
    n_min: int
    wave_troops: int
    waves_in_flight: int
    committed_troops: int
    distance: float
    round_trip_hr: float
    tied_up_crop: float
    expected_haul: float
    haul_source: str
    efficiency_ratio: float
    net_resources_per_hr: float
    marginal_yield_per_troop_hr: float
    off_loss_rate: float


@dataclass(frozen=True)
class AllocationPlan:
    allocations: list[DeadFarmOption]
    unprofitable_village_ids: list[int]
    skipped_no_troops_ids: list[int]
    remaining_surplus: dict[int, dict[str, int]]


def evaluate_village_unit_option(
    target: dict,
    village: VillageSupply,
    unit: str,
    *,
    raid_metrics: RaidMetrics | None = None,
    min_efficiency_ratio: float = 1.05,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    wave_interval_minutes: float = 60.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    map_radius: int = 200,
    min_history_raids: int = 3,
    scout_capture_ratio: float = 0.5,
    max_wave_troops: int | None = None,
    allow_nonstandard_unit: bool = False,
    allow_below_efficiency_floor: bool = False,
) -> DeadFarmOption | None:
    """Evaluate a single (source_village, unit) option for raiding a dead farm."""
    stats = get_unit_stats(village.tribe, unit)
    if allow_nonstandard_unit and stats and stats["category"] != "scout" and stats["attack"] > 0 and stats["carry"] > 0:
        pass
    elif not stats or not is_raiding_unit(village.tribe, unit):
        return None

    tx, ty = int(target["x"]), int(target["y"])
    dist = toroidal_distance(village.x, village.y, tx, ty, map_radius=map_radius)
    if dist <= 0.0:
        return None

    eff_res_level = max(
        int(target.get("scouted_residence_level") or target.get("residence_level") or 0),
        int(target.get("scouted_palace_level") or target.get("palace_level") or 0),
        int(target.get("scouted_command_center_level") or target.get("command_center_level") or 0),
    )
    sol = solve_min_zero_loss_troops(
        attacker_tribe=village.tribe,
        unit=unit,
        smithy_level=int(village.smithy_levels.get(unit, 0) or 0),
        defender_tribe=int(target.get("tribe") or target.get("tribe_id") or 1),
        wall_level=int(target.get("scouted_wall_level") or target.get("wall_level") or 0),
        residence_level=eff_res_level,
        attacker_pop=float(village.population or 100.0),
        defender_pop=float(target.get("player_population") or target.get("population") or 10.0),
        max_expected_loss=max_expected_loss,
    )
    if sol is None:
        return None

    rt_hr = round_trip_hours(
        dist,
        stats["speed"],
        world_speed=world_speed,
        troop_speed_multiplier=troop_speed_multiplier,
        tournament_square_level=village.tournament_square,
    )
    if rt_hr <= 0.0:
        return None

    raw_haul, haul_source = estimate_raw_haul(
        target,
        raid_metrics,
        min_history_raids=min_history_raids,
        scout_capture_ratio=scout_capture_ratio,
    )
    if raw_haul <= 0.0:
        return None

    carry_per_unit = int(stats["carry"])
    upkeep_per_unit = float(stats["upkeep"])
    interval_hr = max(5.0, float(wave_interval_minutes)) / 60.0
    waves_in_flight = max(1, math.ceil(rt_hr / interval_hr))

    # Minimum efficiency floor is strictly > 1.0 (never raid below crop upkeep).
    eff_floor = max(1.0, float(min_efficiency_ratio))

    # Size wave n >= n_min: either n_min or enough to carry raw_haul, picking
    # the size with higher net resources/hour that still clears eff_floor.
    unit_floor = max(sol.n_min, min_troops_for_unit(village.tribe, unit))
    floor_for_haul = max(unit_floor, int(raw_haul // carry_per_unit))
    needed_for_haul = max(unit_floor, math.ceil(raw_haul / carry_per_unit))
    candidates = [unit_floor]
    if floor_for_haul > unit_floor:
        candidates.append(floor_for_haul)
    if needed_for_haul > unit_floor:
        candidates.append(needed_for_haul)
    if max_wave_troops is not None:
        cap = int(max_wave_troops)
        if haul_source == "raid_history_full_upsize" and raw_haul > float(cap * carry_per_unit):
            # High-loot full-bag targets (e.g. 100k+ lootable hitting 7500/7500 at 100 troops)
            # must be allowed to scale past the routine 100-troop cap when the village has idle troops.
            # available_troops are ALREADY idle at home (in-flight waves are already subtracted), so
            # dividing available_troops by waves_in_flight double-counted in-flight waves and trapped
            # long-distance full-bag targets at 100 forever.
            avail_u = int((village.available_troops or {}).get(unit, 0) or 0)
            roster_u = int((getattr(village, "roster_troops", None) or {}).get(unit, 0) or 0)
            sustain_cap = max(
                cap,
                avail_u // 2 if avail_u > 0 else cap,
                roster_u // max(1, waves_in_flight) if roster_u > 0 else cap,
            )
            cap = max(cap, min(1000, sustain_cap, max(unit_floor, int(raw_haul // carry_per_unit))))
        if cap < unit_floor:
            return None
        candidates = [min(c, cap) for c in candidates]

    best_opt: DeadFarmOption | None = None
    for n in dict.fromkeys(candidates):
        expected_haul = min(raw_haul, float(n * carry_per_unit))
        tied_up_crop = n * upkeep_per_unit * rt_hr
        if tied_up_crop <= 0.0:
            continue
        efficiency = expected_haul / tied_up_crop
        if not allow_below_efficiency_floor and efficiency <= eff_floor:
            continue
        if expected_haul <= 0.0:
            continue
        net_per_hr = (expected_haul - tied_up_crop) / interval_hr
        committed = n * waves_in_flight
        marginal = net_per_hr / max(1, committed)
        opt = DeadFarmOption(
            target_village_id=int(target["village_id"]),
            target_x=tx,
            target_y=ty,
            source_village_id=village.village_id,
            source_village_name=village.name,
            tribe=village.tribe,
            unit=unit,
            category=str(stats["category"]),
            n_min=sol.n_min,
            wave_troops=n,
            waves_in_flight=waves_in_flight,
            committed_troops=committed,
            distance=dist,
            round_trip_hr=rt_hr,
            tied_up_crop=tied_up_crop,
            expected_haul=expected_haul,
            haul_source=haul_source,
            efficiency_ratio=efficiency,
            net_resources_per_hr=net_per_hr,
            marginal_yield_per_troop_hr=marginal,
            off_loss_rate=sol.off_loss_rate,
        )
        prefer_full_upsize = (
            haul_source == "raid_history_full_upsize"
            and best_opt is not None
            and opt.wave_troops > best_opt.wave_troops
            and (allow_below_efficiency_floor or opt.efficiency_ratio > eff_floor)
        )
        if best_opt is None or prefer_full_upsize or (opt.net_resources_per_hr, opt.efficiency_ratio) > (
            best_opt.net_resources_per_hr,
            best_opt.efficiency_ratio,
        ):
            best_opt = opt

    return best_opt


def plan_dead_farm_allocations(
    targets: list[dict],
    villages: list[VillageSupply],
    *,
    raid_metrics_by_vid: dict[int, RaidMetrics] | None = None,
    min_efficiency_ratio: float = 1.05,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    wave_interval_minutes: float = 60.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    map_radius: int = 200,
    min_history_raids: int = 3,
    scout_capture_ratio: float = 0.5,
    excluded_coords: set[tuple[int, int]] | None = None,
    max_wave_troops: int | None = None,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    excluded_players: str | list[str] | tuple[str, ...] | set[str] | None = None,
    allow_under_surplus: bool = True,
) -> AllocationPlan:
    """Allocate per-village infantry/cavalry across scouted dead farms.

    1. Evaluates all eligible (village, unit) pairs for every scouted_ready/active target.
    2. Targets with no pair above min_efficiency_ratio are marked unprofitable (never raided).
    3. Profitable targets are greedily allocated in descending marginal net yield per
       committed troop-hour, preferring units with sufficient surplus first.
    4. When allow_under_surplus=True, qualified targets are STILL added to their farm list
       even if current surplus is insufficient (preferring units the village actually has,
       then falling back to the tribe's best standard raiding unit).
    """
    metrics_map = raid_metrics_by_vid or {}
    initial_roster: dict[int, dict[str, int]] = {}
    for v in villages:
        counts = {u: max(0, int(c)) for u, c in v.available_troops.items() if int(c or 0) > 0}
        for u, c in (getattr(v, "roster_troops", None) or {}).items():
            counts[u] = max(counts.get(u, 0), max(0, int(c or 0)))
        initial_roster[v.village_id] = {u: c for u, c in counts.items() if c > 0 and is_raiding_unit(v.tribe, u)}
    remaining: dict[int, dict[str, int]] = {
        vid: dict(units) for vid, units in initial_roster.items()
    }
    excl = {(int(cx), int(cy)) for cx, cy in (excluded_coords or set())}
    eligible_targets = [
        t for t in targets
        if t.get("state") in (STATE_SCOUTED_READY, STATE_ACTIVE)
        and (int(t["x"]), int(t["y"])) not in excl
        and not is_target_excluded(t, excluded_alliances, excluded_players)
    ]

    options_by_target: dict[int, list[DeadFarmOption]] = {}
    unprofitable: list[int] = []

    for target in eligible_targets:
        vid = int(target["village_id"])
        metrics = metrics_map.get(vid)
        opts: list[DeadFarmOption] = []
        for village in villages:
            tribe_units = TRIBE_UNITS.get(village.tribe, {})
            for unit, stats in tribe_units.items():
                if not is_raiding_unit(village.tribe, unit):
                    continue
                if not allow_under_surplus and remaining.get(village.village_id, {}).get(unit, 0) <= 0:
                    continue
                opt = evaluate_village_unit_option(
                    target,
                    village,
                    unit,
                    raid_metrics=metrics,
                    min_efficiency_ratio=min_efficiency_ratio,
                    world_speed=world_speed,
                    troop_speed_multiplier=troop_speed_multiplier,
                    wave_interval_minutes=wave_interval_minutes,
                    max_expected_loss=max_expected_loss,
                    map_radius=map_radius,
                    min_history_raids=min_history_raids,
                    scout_capture_ratio=scout_capture_ratio,
                    max_wave_troops=max_wave_troops,
                )
                if opt is not None:
                    opts.append(opt)

        if not opts:
            unprofitable.append(vid)
        else:
            opts.sort(
                key=lambda o: (
                    o.net_resources_per_hr,
                    raiding_unit_score(o.tribe, o.unit),
                    o.efficiency_ratio,
                    -o.distance,
                ),
                reverse=True,
            )
            options_by_target[vid] = opts

    # Rank targets by best marginal yield per committed troop-hour.
    ranked_vids = sorted(
        options_by_target.keys(),
        key=lambda vid: (
            options_by_target[vid][0].marginal_yield_per_troop_hr,
            options_by_target[vid][0].net_resources_per_hr,
            options_by_target[vid][0].efficiency_ratio,
        ),
        reverse=True,
    )

    allocations: list[DeadFarmOption] = []
    skipped_no_troops: list[int] = []

    for vid in ranked_vids:
        opts = options_by_target[vid]
        owned_opts = [
            o for o in opts
            if initial_roster.get(o.source_village_id, {}).get(o.unit, 0) > 0
        ]
        if owned_opts:
            opts = owned_opts
        elif any(initial_roster.get(o.source_village_id) for o in opts):
            # The village owns raiding units, but none of them can raid this target
            # profitably. Do not fall back to a unit the village does not own: that row
            # can never be sent and surplus activation then parks it as
            # "under_surplus" even when the village has thousands of its own troops
            # (10-Roman-3C (108|90): planned t6 18 while the village owns only t3/t5).
            unprofitable.append(vid)
            continue
        chosen: DeadFarmOption | None = None
        for opt in opts:
            avail = remaining.get(opt.source_village_id, {}).get(opt.unit, 0)
            if avail >= opt.committed_troops:
                chosen = opt
                break
        if chosen is None:
            # Idle-surplus unit fallback: when high-efficiency units (e.g. cavalry t4) are out of
            # surplus, let owned idle units with actual remaining surplus (e.g. 08's idle t1 infantry)
            # raid zero-loss positive-haul targets rather than leaving thousands of troops idle at home.
            target_obj = next((t for t in eligible_targets if int(t["village_id"]) == vid), None)
            if target_obj is not None:
                metrics = metrics_map.get(vid)
                idle_opts: list[DeadFarmOption] = []
                for village in villages:
                    rem_v = remaining.get(village.village_id, {})
                    owned_v = initial_roster.get(village.village_id, {})
                    for unit in sorted(rem_v):
                        if rem_v.get(unit, 0) <= 0 or owned_v.get(unit, 0) <= 0:
                            continue
                        if not is_raiding_unit(village.tribe, unit):
                            continue
                        alt = evaluate_village_unit_option(
                            target_obj,
                            village,
                            unit,
                            raid_metrics=metrics,
                            min_efficiency_ratio=min_efficiency_ratio,
                            world_speed=world_speed,
                            troop_speed_multiplier=troop_speed_multiplier,
                            wave_interval_minutes=wave_interval_minutes,
                            max_expected_loss=max_expected_loss,
                            map_radius=map_radius,
                            min_history_raids=min_history_raids,
                            scout_capture_ratio=scout_capture_ratio,
                            max_wave_troops=max_wave_troops,
                            allow_below_efficiency_floor=True,
                        )
                        if alt is not None and alt.expected_haul > 0.0 and rem_v.get(unit, 0) >= alt.committed_troops:
                            idle_opts.append(alt)
                if idle_opts:
                    idle_opts.sort(
                        key=lambda o: (
                            o.efficiency_ratio,
                            o.net_resources_per_hr,
                            -o.distance,
                        ),
                        reverse=True,
                    )
                    chosen = idle_opts[0]
        if chosen is None and allow_under_surplus:
            # Prefer a unit the village actually has in its roster (most remaining first),
            # then fall back to the tribe's best standard raiding unit by net yield.
            roster_opts = [
                opt for opt in opts
                if initial_roster.get(opt.source_village_id, {}).get(opt.unit, 0) > 0
            ]
            if roster_opts:
                roster_opts.sort(
                    key=lambda o: (
                        o.net_resources_per_hr,
                        raiding_unit_score(o.tribe, o.unit),
                        initial_roster.get(o.source_village_id, {}).get(o.unit, 0),
                        o.efficiency_ratio,
                        -o.distance,
                    ),
                    reverse=True,
                )
                chosen = roster_opts[0]
            elif opts:
                chosen = opts[0]
        if chosen is None:
            skipped_no_troops.append(vid)
            continue
        rem_map = remaining.setdefault(chosen.source_village_id, {})
        if chosen.unit in rem_map:
            rem_map[chosen.unit] = max(0, rem_map[chosen.unit] - chosen.committed_troops)
        allocations.append(chosen)

    # Idle-surplus fallback: troops eat crop even when sitting idle at home, so zero-loss
    # positive-haul targets below min_efficiency_ratio are still raided by owned units with
    # remaining idle surplus, ranked by efficiency_ratio (higher efficiency gets surplus first).
    if unprofitable:
        target_by_vid = {int(t["village_id"]): t for t in eligible_targets}
        idle_candidates: list[tuple[int, list[DeadFarmOption]]] = []
        still_unprofitable: list[int] = []
        for vid in unprofitable:
            target = target_by_vid.get(vid)
            if target is None:
                still_unprofitable.append(vid)
                continue
            metrics = metrics_map.get(vid)
            opts: list[DeadFarmOption] = []
            for village in villages:
                owned_map = initial_roster.get(village.village_id, {})
                for unit in sorted(owned_map):
                    if owned_map.get(unit, 0) <= 0:
                        continue
                    opt = evaluate_village_unit_option(
                        target,
                        village,
                        unit,
                        raid_metrics=metrics,
                        min_efficiency_ratio=min_efficiency_ratio,
                        world_speed=world_speed,
                        troop_speed_multiplier=troop_speed_multiplier,
                        wave_interval_minutes=wave_interval_minutes,
                        max_expected_loss=max_expected_loss,
                        map_radius=map_radius,
                        min_history_raids=min_history_raids,
                        scout_capture_ratio=scout_capture_ratio,
                        max_wave_troops=max_wave_troops,
                        allow_below_efficiency_floor=True,
                    )
                    if opt is not None and opt.expected_haul > 0.0:
                        opts.append(opt)
            if not opts:
                still_unprofitable.append(vid)
            else:
                opts.sort(
                    key=lambda o: (
                        o.efficiency_ratio,
                        o.expected_haul / max(1, o.committed_troops),
                        raiding_unit_score(o.tribe, o.unit),
                        -o.distance,
                    ),
                    reverse=True,
                )
                idle_candidates.append((vid, opts))

        idle_candidates.sort(
            key=lambda item: (
                item[1][0].efficiency_ratio,
                item[1][0].expected_haul,
                -item[0],
            ),
            reverse=True,
        )
        for vid, opts in idle_candidates:
            chosen = None
            for opt in opts:
                avail = remaining.get(opt.source_village_id, {}).get(opt.unit, 0)
                if avail >= opt.committed_troops:
                    chosen = opt
                    break
            if chosen is None:
                still_unprofitable.append(vid)
                continue
            rem_map = remaining.setdefault(chosen.source_village_id, {})
            rem_map[chosen.unit] = max(0, rem_map.get(chosen.unit, 0) - chosen.committed_troops)
            allocations.append(chosen)
        unprofitable = still_unprofitable

    return AllocationPlan(
        allocations=allocations,
        unprofitable_village_ids=unprofitable,
        skipped_no_troops_ids=skipped_no_troops,
        remaining_surplus=remaining,
    )


def parse_raid_village_specs(
    raw: str | list[str] | tuple[str, ...] | None,
) -> list[tuple[str, str | None]]:
    """Parse per-village raiding & scout pairing specs.

    Examples:
      "08:12,09:09" -> [("08", "12"), ("09", "09")]
      "08,09"       -> [("08", None), ("09", None)]
      ""            -> []
    Raises ValueError on malformed tokens like ":12" or "08:" or "08:12:99".
    """
    if raw is None:
        return []
    tokens = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for item in tokens:
        tok = str(item).strip()
        if not tok:
            continue
        if ":" in tok:
            parts = tok.split(":")
            if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
                raise ValueError(f"Invalid raid_villages entry: {tok!r} (expected 'raider' or 'raider:scout')")
            raider = parts[0].strip()
            scout: str | None = parts[1].strip()
        else:
            raider = tok
            scout = None
        key = raider.lower()
        if key not in seen:
            seen.add(key)
            out.append((raider, scout))
    return out


def _find_village_by_token(villages: list[VillageSupply], token: str) -> VillageSupply | None:
    tok = token.strip().lower()
    if not tok:
        return None
    best: VillageSupply | None = None
    best_score = 0
    for v in villages:
        score = _village_token_match_score(v, tok)
        if score > best_score:
            best = v
            best_score = score
            if score == 2:
                return v
    return best


def resolve_raid_village_pairs(
    villages: list[VillageSupply],
    *,
    raid_villages: str | list[str] | tuple[str, ...] = "",
    scout_villages: str | list[str] | tuple[str, ...] = "",
    map_radius: int = 200,
) -> list[tuple[VillageSupply, VillageSupply | None]]:
    """Resolve enabled raiding villages and each one's paired scout village.

    - If raid_villages is empty, all provided villages are enabled.
    - If an entry has an explicit :scout (e.g. "08:12" or "09:09"), that exact
      scout village is paired (only if it currently has >= 1 scout).
    - If :scout is omitted (e.g. "08"), falls back to the nearest eligible village
      in scout_villages (or nearest village with scouts if scout_villages is empty).
    """
    specs = parse_raid_village_specs(raid_villages)
    pairs: list[tuple[VillageSupply, VillageSupply | None]] = []

    if not specs:
        for v in villages:
            sel = select_scout_village(
                v.x, v.y, villages, configured_scout_villages=scout_villages, map_radius=map_radius
            )
            pairs.append((v, sel[0] if sel else None))
        return pairs

    for raider_tok, scout_tok in specs:
        raider = _find_village_by_token(villages, raider_tok)
        if raider is None:
            continue
        if scout_tok is not None:
            sv = _find_village_by_token(villages, scout_tok)
            if sv is not None:
                su = scout_unit_for_tribe(sv.tribe)
                if su and int(sv.available_troops.get(su, 0) or 0) >= 1:
                    pairs.append((raider, sv))
                    continue
            pairs.append((raider, None))
        else:
            sel = select_scout_village(
                raider.x, raider.y, villages, configured_scout_villages=scout_villages, map_radius=map_radius
            )
            pairs.append((raider, sel[0] if sel else None))
    return pairs


def select_scout_village_for_raider(
    raider_village: VillageSupply,
    target_x: int,
    target_y: int,
    villages: list[VillageSupply],
    *,
    raid_villages: str | list[str] | tuple[str, ...] = "",
    scout_villages: str | list[str] | tuple[str, ...] = "",
    map_radius: int = 200,
) -> tuple[VillageSupply, str] | None:
    """Pick the scout village for a given raiding village, respecting explicit raider:scout pairing."""
    specs = parse_raid_village_specs(raid_villages)
    for raider_tok, scout_tok in specs:
        if village_matches_selector(raider_village, [raider_tok]):
            if scout_tok is not None:
                sv = _find_village_by_token(villages, scout_tok)
                if sv is None:
                    return None
                su = scout_unit_for_tribe(sv.tribe)
                if su and int(sv.available_troops.get(su, 0) or 0) >= 1:
                    return sv, su
                return None
            break
    return select_scout_village(
        target_x, target_y, villages, configured_scout_villages=scout_villages, map_radius=map_radius
    )


@dataclass(frozen=True)
class PerVillagePlan:
    source_village_id: int
    source_village_name: str
    scout_village_id: int | None
    scout_village_name: str | None
    probe_allocations: list[DeadFarmOption]
    tiered_allocations: list[DeadFarmOption]
    unprofitable_village_ids: list[int]
    skipped_no_troops_ids: list[int]
    remaining_surplus: dict[str, int]


def plan_per_village_dead_farms(
    targets: list[dict],
    villages: list[VillageSupply],
    *,
    raid_villages: str | list[str] | tuple[str, ...] = "",
    scout_villages: str | list[str] | tuple[str, ...] = "",
    raid_metrics_by_vid: dict[int, RaidMetrics] | None = None,
    probe_min_raids: int = 2,
    min_efficiency_ratio: float = 1.05,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    wave_interval_minutes: float = 60.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    map_radius: int = 200,
    scout_capture_ratio: float = 0.5,
    excluded_coords: set[tuple[int, int]] | None = None,
    max_probe_wave_troops: int = 50,
    max_wave_troops: int = 100,
    excluded_alliances: str | list[str] | tuple[str, ...] | set[str] | None = None,
    excluded_players: str | list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict[int, PerVillagePlan]:
    """Optimize dead-farm probe & efficiency-tiered allocations per enabled raiding village.

    - Only villages enabled in raid_villages (or all villages if empty) raid dead farms.
    - Each raiding village optimizes strictly within its own surplus troop pool (protecting
      oasis steady reserves).
    - Targets with fewer than probe_min_raids recorded raids are placed into
      probe_allocations first (using n_min / Stage-2 estimate) to measure real haul.
    - Once a target has >= probe_min_raids raids, real 24h avg_haul determines whether
      it graduates to tiered_allocations or is deactivated in unprofitable_village_ids.
    """
    metrics_map = raid_metrics_by_vid or {}
    min_raids = max(1, int(probe_min_raids))
    pairs = resolve_raid_village_pairs(
        villages,
        raid_villages=raid_villages,
        scout_villages=scout_villages,
        map_radius=map_radius,
    )
    if not pairs:
        return {}

    enabled_raiders = [raider for raider, _ in pairs]
    scout_by_raider = {raider.village_id: scout for raider, scout in pairs}

    excl = {(int(cx), int(cy)) for cx, cy in (excluded_coords or set())}
    eligible_targets = [
        t for t in targets
        if t.get("state") in (STATE_SCOUTED_READY, STATE_ACTIVE)
        and (int(t["x"]), int(t["y"])) not in excl
    ]

    # Assign each target to its nearest enabled raiding village so two villages do not
    # duplicate the same dead farm slot.
    targets_by_raider: dict[int, list[dict]] = {r.village_id: [] for r in enabled_raiders}
    for target in eligible_targets:
        tx, ty = int(target["x"]), int(target["y"])
        nearest = min(
            enabled_raiders,
            key=lambda r: (toroidal_distance(r.x, r.y, tx, ty, map_radius=map_radius), r.village_id),
        )
        targets_by_raider[nearest.village_id].append(target)

    plans: dict[int, PerVillagePlan] = {}
    for raider in enabled_raiders:
        v_targets = targets_by_raider[raider.village_id]
        tiered_targets = []
        probe_targets = []
        for t in v_targets:
            m = metrics_map.get(int(t["village_id"]))
            if m is not None and m.raid_count >= min_raids:
                tiered_targets.append(t)
            else:
                probe_targets.append(t)

        # Tiered targets get first claim on surplus with max_wave_troops (default 100)
        tiered_plan = plan_dead_farm_allocations(
            tiered_targets,
            [raider],
            raid_metrics_by_vid=metrics_map,
            min_efficiency_ratio=min_efficiency_ratio,
            world_speed=world_speed,
            troop_speed_multiplier=troop_speed_multiplier,
            wave_interval_minutes=wave_interval_minutes,
            max_expected_loss=max_expected_loss,
            map_radius=map_radius,
            min_history_raids=min_raids,
            scout_capture_ratio=scout_capture_ratio,
            max_wave_troops=max_wave_troops,
            excluded_alliances=excluded_alliances,
            excluded_players=excluded_players,
        )
        rem_after_tiered = dict(tiered_plan.remaining_surplus.get(raider.village_id, {}))
        raider_for_probe = VillageSupply(
            village_id=raider.village_id,
            name=raider.name,
            x=raider.x,
            y=raider.y,
            tribe=raider.tribe,
            available_troops=rem_after_tiered,
            tournament_square=raider.tournament_square,
            smithy_levels=raider.smithy_levels,
            population=raider.population,
            roster_troops=dict(raider.roster_troops),
        )
        probe_plan = plan_dead_farm_allocations(
            probe_targets,
            [raider_for_probe],
            raid_metrics_by_vid=metrics_map,
            min_efficiency_ratio=min_efficiency_ratio,
            world_speed=world_speed,
            troop_speed_multiplier=troop_speed_multiplier,
            wave_interval_minutes=wave_interval_minutes,
            max_expected_loss=max_expected_loss,
            map_radius=map_radius,
            min_history_raids=min_raids,
            scout_capture_ratio=scout_capture_ratio,
            max_wave_troops=max_probe_wave_troops,
            excluded_alliances=excluded_alliances,
            excluded_players=excluded_players,
        )

        # Unproven probe waves are shrunk down near n_min/5 by wave sizing right after planning.
        # Compute realistic remaining surplus (reserving tiered + capped probe waves) so zero-loss
        # positive-haul probe targets below min_efficiency_ratio are not falsely marked unprofitable
        # when the village actually has thousands of idle troops (e.g. 11-Teuton-2C).
        probe_allocs = list(probe_plan.allocations)
        final_unprofitable = list(tiered_plan.unprofitable_village_ids)
        if probe_plan.unprofitable_village_ids:
            realistic_rem = dict(rem_after_tiered)
            for _po in probe_allocs:
                _u = _po.unit
                if _u in realistic_rem:
                    _est_wave = max(int(_po.n_min or 1), min(int(_po.wave_troops or 1), 5))
                    _est_commit = _est_wave * max(1, int(_po.waves_in_flight or 1))
                    realistic_rem[_u] = max(0, int(realistic_rem.get(_u, 0)) - _est_commit)
            _unprof_set = set(probe_plan.unprofitable_village_ids)
            _retry_targets = [t for t in probe_targets if int(t["village_id"]) in _unprof_set]
            if any(v > 0 for v in realistic_rem.values()) and _retry_targets:
                _raider_retry = VillageSupply(
                    village_id=raider.village_id,
                    name=raider.name,
                    x=raider.x,
                    y=raider.y,
                    tribe=raider.tribe,
                    available_troops=realistic_rem,
                    tournament_square=raider.tournament_square,
                    smithy_levels=raider.smithy_levels,
                    population=raider.population,
                    roster_troops=dict(raider.roster_troops),
                )
                _retry_plan = plan_dead_farm_allocations(
                    _retry_targets,
                    [_raider_retry],
                    raid_metrics_by_vid=metrics_map,
                    min_efficiency_ratio=min_efficiency_ratio,
                    world_speed=world_speed,
                    troop_speed_multiplier=troop_speed_multiplier,
                    wave_interval_minutes=wave_interval_minutes,
                    max_expected_loss=max_expected_loss,
                    map_radius=map_radius,
                    min_history_raids=min_raids,
                    scout_capture_ratio=scout_capture_ratio,
                    max_wave_troops=max_probe_wave_troops,
                    excluded_alliances=excluded_alliances,
                    excluded_players=excluded_players,
                )
                probe_allocs.extend(_retry_plan.allocations)
                final_unprofitable.extend(_retry_plan.unprofitable_village_ids)
            else:
                final_unprofitable.extend(probe_plan.unprofitable_village_ids)

        sv = scout_by_raider.get(raider.village_id)
        plans[raider.village_id] = PerVillagePlan(
            source_village_id=raider.village_id,
            source_village_name=raider.name,
            scout_village_id=sv.village_id if sv else None,
            scout_village_name=sv.name if sv else None,
            probe_allocations=probe_allocs,
            tiered_allocations=list(tiered_plan.allocations),
            unprofitable_village_ids=final_unprofitable,
            skipped_no_troops_ids=list(tiered_plan.skipped_no_troops_ids) + list(probe_plan.skipped_no_troops_ids),
            remaining_surplus=dict(probe_plan.remaining_surplus.get(raider.village_id, {})),
        )

    return plans


def switch_probes_off_oasis_units(
    plans: dict[int, PerVillagePlan],
    villages: list[VillageSupply],
    targets_by_vid: dict[int, dict],
    oasis_units_by_village: dict[int, set[str]],
    *,
    raid_metrics_by_vid: dict[int, RaidMetrics] | None = None,
    min_efficiency_ratio: float = 1.05,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    wave_interval_minutes: float = 60.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    map_radius: int = 200,
    min_history_raids: int = 3,
    scout_capture_ratio: float = 0.5,
    max_probe_wave_troops: int = 50,
    surplus_by_village: dict[int, dict[str, int]] | None = None,
) -> list[tuple[int, int, str, int, str, int]]:
    """Move probe allocations on oasis villages onto a unit the oasis lists do not use.

    On an oasis village, auto-dead-* rows may only be sent from the surplus above the oasis
    burst reserve. On 08 that reserve (~60 t5/t6) sat at or above the usual home t5/t6, so
    probe rows of 21-50 t5 never fitted. A unit no oasis row uses (e.g. Gaul t1, hundreds at
    home) has no oasis reserve, so the probe goes out from real surplus without touching the
    troops oasis batches need. Probe waves of the new unit are sized to at least the
    zero-loss minimum. Returns (source, target, old_unit, old_n, new_unit, new_n) changes.
    """
    from dataclasses import replace

    metrics_map = raid_metrics_by_vid or {}
    by_vid = {v.village_id: v for v in villages}
    changes: list[tuple[int, int, str, int, str, int]] = []
    for vid, plan in plans.items():
        oasis_units = {str(u) for u in (oasis_units_by_village.get(int(vid)) or set())}
        village = by_vid.get(int(vid))
        if not oasis_units or village is None:
            continue
        roster = dict(village.roster_troops or {})
        for u, c in (village.available_troops or {}).items():
            roster[u] = max(int(roster.get(u, 0) or 0), int(c or 0))
        spare = [
            u for u, c in roster.items()
            if int(c or 0) > 0 and str(u) not in oasis_units
        ]
        v_surplus = (surplus_by_village or {}).get(int(vid)) or {}
        if not spare and not v_surplus:
            continue
        new_probes = []
        for opt in plan.probe_allocations:
            if str(opt.unit) not in oasis_units:
                new_probes.append(opt)
                continue
            target = targets_by_vid.get(int(opt.target_village_id))
            best = None
            if target is not None and spare:
                for allow_below in (False, True):
                    for unit in sorted(spare):
                        if allow_below and v_surplus and int(v_surplus.get(unit, 0) or 0) <= 0:
                            continue
                        alt = evaluate_village_unit_option(
                            target,
                            village,
                            unit,
                            raid_metrics=metrics_map.get(int(opt.target_village_id)),
                            min_efficiency_ratio=min_efficiency_ratio,
                            world_speed=world_speed,
                            troop_speed_multiplier=troop_speed_multiplier,
                            wave_interval_minutes=wave_interval_minutes,
                            max_expected_loss=max_expected_loss,
                            map_radius=map_radius,
                            min_history_raids=min_history_raids,
                            scout_capture_ratio=scout_capture_ratio,
                            max_wave_troops=max_probe_wave_troops,
                            allow_nonstandard_unit=True,
                            allow_below_efficiency_floor=allow_below,
                        )
                        if alt is None or alt.expected_haul <= 0.0:
                            continue
                        if allow_below and v_surplus and int(v_surplus.get(unit, 0) or 0) < max(1, int(alt.wave_troops or 0)):
                            continue
                        key = (alt.net_resources_per_hr, int(roster.get(unit, 0) or 0))
                        if best is None or key > best[0]:
                            best = (key, alt)
                    if best is not None:
                        break
            if best is None and target is not None and v_surplus:
                cur_surp = int(v_surplus.get(str(opt.unit), 0) or 0)
                for unit in sorted(u for u, c in roster.items() if int(c or 0) > 0 and str(u) != str(opt.unit)):
                    alt_surp = int(v_surplus.get(str(unit), 0) or 0)
                    if alt_surp <= cur_surp:
                        continue
                    alt = evaluate_village_unit_option(
                        target,
                        village,
                        unit,
                        raid_metrics=metrics_map.get(int(opt.target_village_id)),
                        min_efficiency_ratio=min_efficiency_ratio,
                        world_speed=world_speed,
                        troop_speed_multiplier=troop_speed_multiplier,
                        wave_interval_minutes=wave_interval_minutes,
                        max_expected_loss=max_expected_loss,
                        map_radius=map_radius,
                        min_history_raids=min_history_raids,
                        scout_capture_ratio=scout_capture_ratio,
                        max_wave_troops=max_probe_wave_troops,
                    )
                    if alt is None or alt_surp < max(1, int(alt.wave_troops or 0)):
                        continue
                    key = (alt_surp, alt.net_resources_per_hr)
                    if best is None or key > best[0]:
                        best = (key, alt)
            if best is None:
                new_probes.append(opt)
                continue
            alt = best[1]
            changes.append((int(vid), int(opt.target_village_id), str(opt.unit), int(opt.wave_troops), str(alt.unit), int(alt.wave_troops)))
            new_probes.append(alt)
        plans[vid] = replace(plan, probe_allocations=new_probes)
    return changes


def rebalance_surplus_blocked_allocations(
    plans: dict[int, PerVillagePlan],
    villages: list[VillageSupply],
    targets_by_vid: dict[int, dict],
    budgets: dict[int, dict[str, int]],
    current_active: dict[int, dict[int, bool]],
    *,
    holders: dict[int, int] | None = None,
    oasis_units_by_village: dict[int, set[str]] | None = None,
    raid_metrics_by_vid: dict[int, RaidMetrics] | None = None,
    probe_min_raids: int = 2,
    min_efficiency_ratio: float = 1.05,
    world_speed: float = 1.0,
    troop_speed_multiplier: float = 1.0,
    wave_interval_minutes: float = 60.0,
    max_expected_loss: float = DEFAULT_MAX_EXPECTED_LOSS,
    map_radius: int = 200,
    max_probe_wave_troops: int = 50,
    max_wave_troops: int = 100,
    max_rebalances: int | None = None,
) -> tuple[dict[int, PerVillagePlan], list[tuple[int, int, int, str, int]]]:
    """Move qualified dead farms the nearest raider cannot staff to a raider that can.

    Targets are assigned to their nearest enabled raider. When that village's surplus
    (home troops minus the oasis burst reserve) cannot cover a qualified row, the row
    stays inactive there even if another enabled raider has thousands of idle troops.
    Such rows (never one that is active on its current village) are moved to the closest
    other enabled raider whose own surplus covers a profitable option with a unit that
    village owns. Returns the updated plans and
    (target_village_id, from_village_id, to_village_id, unit, troops) moves.
    """
    from dataclasses import replace

    metrics_map = raid_metrics_by_vid or {}
    by_vid = {int(v.village_id): v for v in villages}
    left: dict[int, dict[str, int]] = {
        int(vid): {str(u): max(0, int(c or 0)) for u, c in (b or {}).items()}
        for vid, b in budgets.items()
    }
    probes: dict[int, list[DeadFarmOption]] = {vid: list(p.probe_allocations) for vid, p in plans.items()}
    tiered: dict[int, list[DeadFarmOption]] = {vid: list(p.tiered_allocations) for vid, p in plans.items()}

    def owned_units(v: VillageSupply) -> set[str]:
        counts: dict[str, int] = {}
        for src in (v.available_troops or {}, getattr(v, "roster_troops", None) or {}):
            for u, c in src.items():
                counts[str(u)] = max(counts.get(str(u), 0), int(c or 0))
        return {u for u, c in counts.items() if c > 0 and is_raiding_unit(v.tribe, u)}

    holder_map = {int(k): int(v) for k, v in (holders or {}).items()}
    # Source village keeps rows that fit its surplus: active rows first, then smallest.
    # If another enabled raider ALREADY holds an active slot for this target, defer to the
    # active holder (treated as blocked on src) so brief surplus spikes on src never yank
    # active rows back and cause delete/re-add churn.
    blocked: list[tuple[int, DeadFarmOption, str]] = []
    active_full_blocked: list[tuple[int, DeadFarmOption, str]] = []
    for vid in plans:
        rows = [(o, "probe") for o in probes[vid]] + [(o, "tier") for o in tiered[vid]]
        act = current_active.get(int(vid), {})
        rows.sort(key=lambda r: (
            0 if act.get(int(r[0].target_village_id)) else 1,
            int(r[0].wave_troops or 0),
            int(r[0].target_village_id),
        ))
        budget = left.get(int(vid))
        for opt, stage in rows:
            tvid = int(opt.target_village_id)
            holder = holder_map.get(tvid)
            if (
                holder is not None
                and holder != int(vid)
                and holder in plans
                and current_active.get(holder, {}).get(tvid)
                and not act.get(tvid)
            ):
                blocked.append((int(vid), opt, stage))
                continue
            unit = str(opt.unit)
            need = max(1, int(opt.wave_troops or 0))
            if budget is not None and budget.get(unit, 0) >= need:
                budget[unit] -= need
                continue
            if act.get(tvid):
                if getattr(opt, "haul_source", "") == "raid_history_full_upsize":
                    active_full_blocked.append((int(vid), opt, stage))
                continue
            blocked.append((int(vid), opt, stage))

    moves: list[tuple[int, int, int, str, int]] = []

    def _place(opt_target: int, src_vid: int, dest_vid: int, stage_name: str, alt: DeadFarmOption) -> None:
        if stage_name == "probe":
            probes[src_vid] = [o for o in probes[src_vid] if o.target_village_id != opt_target]
            probes[dest_vid].append(alt)
        else:
            tiered[src_vid] = [o for o in tiered[src_vid] if o.target_village_id != opt_target]
            tiered[dest_vid].append(alt)

    oasis_u_map = {int(k): {str(u) for u in v} for k, v in (oasis_units_by_village or {}).items()}

    def _best_owned(dest: VillageSupply, target: dict, stage_name: str, budget: dict[str, int]) -> DeadFarmOption | None:
        dest_oasis = oasis_u_map.get(int(dest.village_id), set())
        for allow_below in (False, True):
            best: tuple[tuple[int, float, float], DeadFarmOption] | None = None
            for unit in sorted(owned_units(dest)):
                alt = evaluate_village_unit_option(
                    target,
                    dest,
                    unit,
                    raid_metrics=metrics_map.get(int(target["village_id"])),
                    min_efficiency_ratio=min_efficiency_ratio,
                    world_speed=world_speed,
                    troop_speed_multiplier=troop_speed_multiplier,
                    wave_interval_minutes=wave_interval_minutes,
                    max_expected_loss=max_expected_loss,
                    map_radius=map_radius,
                    min_history_raids=probe_min_raids,
                    max_wave_troops=max_probe_wave_troops if stage_name == "probe" else max_wave_troops,
                    allow_below_efficiency_floor=allow_below,
                )
                if alt is None or alt.expected_haul <= 0.0 or budget.get(unit, 0) < max(1, int(alt.wave_troops or 0)):
                    continue
                non_oasis = 0 if str(unit) in dest_oasis else 1
                rank = (non_oasis, alt.net_resources_per_hr, alt.efficiency_ratio)
                if best is None or rank > best[0]:
                    best = (rank, alt)
            if best is not None:
                return best[1]
        return None

    # Active full-bag rows whose planned unit lacks surplus (e.g. oasis-reserved t4 on 08)
    # switch in-place to an idle unit on the SAME village that has surplus (e.g. 08's idle t1/t6),
    # rather than staying frozen at low troops while thousands of troops sit idle at home.
    for src, opt, stage in active_full_blocked:
        target = targets_by_vid.get(int(opt.target_village_id))
        src_budget = left.get(src)
        if target is None or src_budget is None or src not in by_vid:
            continue
        alt_same = _best_owned(by_vid[src], target, stage, src_budget)
        if alt_same is not None:
            src_budget[str(alt_same.unit)] -= max(1, int(alt_same.wave_troops or 0))
            _place(int(opt.target_village_id), src, src, stage, alt_same)
            moves.append((int(opt.target_village_id), src, src, str(alt_same.unit), int(alt_same.wave_troops)))

    # Keep a row on the village that already holds it (from an earlier rebalance) while that
    # village can still staff it, so rows do not bounce back to a nearest village that cannot.
    still_blocked: list[tuple[int, DeadFarmOption, str]] = []
    for src, opt, stage in blocked:
        holder = holder_map.get(int(opt.target_village_id))
        target = targets_by_vid.get(int(opt.target_village_id))
        if holder is None or holder == src or holder not in plans or target is None:
            still_blocked.append((src, opt, stage))
            continue
        budget = left.get(holder)
        alt = _best_owned(by_vid[holder], target, stage, budget) if budget is not None and holder in by_vid else None
        if alt is None:
            still_blocked.append((src, opt, stage))
            continue
        budget[str(alt.unit)] -= max(1, int(alt.wave_troops or 0))
        _place(int(opt.target_village_id), src, holder, stage, alt)
        moves.append((int(opt.target_village_id), src, holder, str(alt.unit), int(alt.wave_troops)))

    new_cross_rebalances = 0
    for src, opt, stage in still_blocked:
        target = targets_by_vid.get(int(opt.target_village_id))
        if target is None:
            continue
        # First check if src itself has an idle unit with surplus (e.g. 08's 15k idle t1 infantry)
        # that can staff this nearby target before shipping it away to a farther village.
        src_budget = left.get(src)
        if src_budget is not None and src in by_vid:
            src_alt = _best_owned(by_vid[src], target, stage, src_budget)
            if src_alt is not None:
                src_budget[str(src_alt.unit)] -= max(1, int(src_alt.wave_troops or 0))
                _place(int(opt.target_village_id), src, src, stage, src_alt)
                moves.append((int(opt.target_village_id), src, src, str(src_alt.unit), int(src_alt.wave_troops)))
                continue
        if max_rebalances is not None and new_cross_rebalances >= int(max_rebalances):
            continue
        tx, ty = int(target["x"]), int(target["y"])
        candidates = sorted(
            (v for v in by_vid.values() if int(v.village_id) != src and int(v.village_id) in plans),
            key=lambda v: (toroidal_distance(v.x, v.y, tx, ty, map_radius=map_radius), v.village_id),
        )
        best_choice: tuple[int, float, int, VillageSupply, DeadFarmOption] | None = None
        for dest in candidates:
            budget = left.get(int(dest.village_id))
            if budget is None:
                continue
            alt = _best_owned(dest, target, stage, budget)
            if alt is None:
                continue
            dest_oasis = oasis_u_map.get(int(dest.village_id), set())
            uses_oasis = 1 if str(alt.unit) in dest_oasis else 0
            dist = toroidal_distance(dest.x, dest.y, tx, ty, map_radius=map_radius)
            key = (uses_oasis, dist, int(dest.village_id))
            if best_choice is None or key < best_choice[:3]:
                best_choice = (*key, dest, alt)
            if uses_oasis == 0:
                break
        if best_choice is not None:
            _uo, _d, _dv, dest, best = best_choice
            new_cross_rebalances += 1
            budget = left[int(dest.village_id)]
            budget[str(best.unit)] -= max(1, int(best.wave_troops or 0))
            if stage == "probe":
                probes[src] = [o for o in probes[src] if o.target_village_id != opt.target_village_id]
                probes[int(dest.village_id)].append(best)
            else:
                tiered[src] = [o for o in tiered[src] if o.target_village_id != opt.target_village_id]
                tiered[int(dest.village_id)].append(best)
            moves.append((int(opt.target_village_id), src, int(dest.village_id), str(best.unit), int(best.wave_troops)))

    # Also rescue targets left in unprofitable_village_ids or skipped_no_troops_ids solely because
    # their nearest raider ran out of troops/units (e.g. 08 exhausted t4/t6 while holding 11k idle t1,
    # or 02/07-1C/10-Roman-3C hold idle troops). Never leave an actively raiding zero-loss target in
    # unprofitable_village_ids where sync would delete/deactivate it.
    unprof_map: dict[int, list[int]] = {vid: list(p.unprofitable_village_ids) for vid, p in plans.items()}
    skipped_map: dict[int, list[int]] = {vid: list(p.skipped_no_troops_ids) for vid, p in plans.items()}
    for src in list(unprof_map.keys()):
        remaining_unprof: list[int] = []
        remaining_skipped: list[int] = []
        rescue_items = [(int(u), "unprof") for u in unprof_map[src]] + [(int(u), "skipped") for u in skipped_map.get(src, [])]
        for uvid_i, origin_bucket in rescue_items:
            target = targets_by_vid.get(uvid_i)
            if target is None or str(target.get("state") or "") not in (STATE_SCOUTED_READY, STATE_ACTIVE):
                (remaining_unprof if origin_bucket == "unprof" else remaining_skipped).append(uvid_i)
                continue
            if str(target.get("fail_reason") or "").startswith("zero_haul_cranny"):
                (remaining_unprof if origin_bucket == "unprof" else remaining_skipped).append(uvid_i)
                continue
            m = metrics_map.get(uvid_i)
            stage = "tier" if (m is not None and m.raid_count >= max(1, int(probe_min_raids))) else "probe"
            tx, ty = int(target["x"]), int(target["y"])
            placed = False
            # Never yank an already-active slot away from a village that can still staff it:
            # if another enabled village currently holds an active slot, try that active holder FIRST;
            # otherwise try src's idle units first (e.g. 08's t1), then inactive holder, then nearest.
            holder = holder_map.get(uvid_i)
            holder_is_active = (
                holder is not None
                and holder != src
                and holder in by_vid
                and holder in plans
                and bool(current_active.get(holder, {}).get(uvid_i))
            )
            cand_order = []
            if holder_is_active:
                cand_order.append(by_vid[holder])
            if src in by_vid:
                cand_order.append(by_vid[src])
            if not holder_is_active and holder is not None and holder != src and holder in by_vid and holder in plans:
                cand_order.append(by_vid[holder])
            cand_order.extend(sorted(
                (v for v in by_vid.values() if int(v.village_id) != src and int(v.village_id) != holder and int(v.village_id) in plans),
                key=lambda v: (toroidal_distance(v.x, v.y, tx, ty, map_radius=map_radius), int(v.village_id)),
            ))
            for dest in cand_order:
                budget = left.get(int(dest.village_id))
                if budget is None:
                    continue
                alt = _best_owned(dest, target, stage, budget)
                if alt is None:
                    continue
                budget[str(alt.unit)] -= max(1, int(alt.wave_troops or 0))
                if stage == "probe":
                    probes[int(dest.village_id)].append(alt)
                else:
                    tiered[int(dest.village_id)].append(alt)
                moves.append((uvid_i, int(src), int(dest.village_id), str(alt.unit), int(alt.wave_troops)))
                placed = True
                break
            if not placed:
                (remaining_unprof if origin_bucket == "unprof" else remaining_skipped).append(uvid_i)
        unprof_map[src] = remaining_unprof
        skipped_map[src] = remaining_skipped

    out = {
        vid: replace(
            p,
            probe_allocations=probes[vid],
            tiered_allocations=tiered[vid],
            unprofitable_village_ids=unprof_map[vid],
            skipped_no_troops_ids=skipped_map[vid],
        )
        for vid, p in plans.items()
    }
    return out, moves
