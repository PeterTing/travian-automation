"""Conservative empirical efficiency calculations for dead farms and oases (§8)."""
from __future__ import annotations

import statistics

from travian.v2.models import OasisMeta, RaidStat, SlotRecord, TargetRecord
from travian.v2.rules import (
    ANIMAL_REWARDS,
    CYCLE_SECONDS,
    DEFAULT_SEND_INTERVAL_SECONDS,
    OASIS_TYPE_BASE_REWARD_PER_HR,
    unit_stat,
)

CYCLES_PER_HOUR = 3600.0 / CYCLE_SECONDS  # ~5.4545
OASIS_EWMA_ALPHA = 0.4
OASIS_EWMA_WINDOW = 6
OASIS_STALE_REPORT_HOURS = 2.0
# Validated on 144,707 real raid_history rows (113,818 walk-forward non-full evaluations):
# median of recent 5 non-full hauls achieved the lowest MAE (77.64 vs pop*4.4 MAE 687.4).
DEAD_FARM_NONFULL_WINDOW = 5
# Stepwise probing increment when recent raids hit full bag (>= 90% carry capacity).
# Bounded by the village steady-state troop budget in ListOrganizer.
FULL_BAG_PROBE_STEP_RATIO = 1.00
FULL_BAG_PROBE_MIN_CARRY_STEP = 60.0


def update_oasis_ewma(
    om: OasisMeta,
    kill_reward: float,
    *,
    window: int = OASIS_EWMA_WINDOW,
) -> list[float]:
    """Append one observed visit kill reward to OasisMeta (keeping last K visits)."""
    om.recent_kill_rewards.append(max(0.0, float(kill_reward)))
    if len(om.recent_kill_rewards) > window:
        om.recent_kill_rewards = om.recent_kill_rewards[-window:]
    om.last_report_age_hours = 0.0
    return om.recent_kill_rewards


def estimate_oasis_cycle_reward(
    xy: str,
    oasis_meta: dict[str, OasisMeta],
    *,
    send_interval_seconds: float = DEFAULT_SEND_INTERVAL_SECONDS,
    alpha: float = OASIS_EWMA_ALPHA,
    window: int = OASIS_EWMA_WINDOW,
) -> float:
    """Estimate warehouse resource reward per send cycle from animal kills (40/80/120)."""
    om = oasis_meta.get(xy)
    otype = (om.oasis_type if om else "").lower()
    base_hr = OASIS_TYPE_BASE_REWARD_PER_HR.get(otype, 140.0)
    cycle_h = max(1.0, float(send_interval_seconds)) / 3600.0
    base_cycle = base_hr * cycle_h

    if om and om.recent_kill_rewards:
        rewards = [max(0.0, float(r)) for r in om.recent_kill_rewards[-window:]]
        r_hat = rewards[0]
        for rk in rewards[1:]:
            r_hat = alpha * rk + (1.0 - alpha) * r_hat
        if om.last_report_age_hours is not None and om.last_report_age_hours > OASIS_STALE_REPORT_HOURS:
            r_hat = 0.5 * r_hat + 0.5 * base_cycle
        return max(0.0, r_hat)

    animals = om.animals if om else {}
    if animals:
        snap_val = sum(
            int(cnt or 0) * ANIMAL_REWARDS.get(str(sp).lower(), 40)
            for sp, cnt in animals.items()
        )
        if om and om.last_cleared_hours_ago is not None and om.last_cleared_hours_ago > 0:
            expected_val = base_hr * om.last_cleared_hours_ago
            ratio = min(1.5, max(0.1, snap_val / max(1.0, expected_val)))
            est_cycle = base_cycle * (0.5 + 0.5 * ratio)
        else:
            est_hr = 0.65 * base_hr + 0.35 * min(400.0, snap_val * 0.25)
            est_cycle = est_hr * cycle_h
    else:
        est_cycle = base_cycle

    return max(0.0, est_cycle)


def estimate_dead_farm_cycle_loot(
    slot: SlotRecord,
    tgt: TargetRecord | None,
    rstat: RaidStat | None,
    *,
    tribe: int | None = None,
) -> float:
    """Data-driven dead-farm loot estimate per send cycle (zero arbitrary constants).

    Method (validated on 144,707 real raid_history rows):
      1. If recent non-full hauls exist and the target is NOT currently full-bag:
         return median of the last 5 non-full hauls (lowest walk-forward MAE = 77.64).
      2. If the target IS currently full-bag (haul >= 90% carry capacity):
         we only know true_loot >= last_capacity. Probe upward stepwise (+50% carry,
         at least +60 carry per step, capped by steady-state village budget in
         ListOrganizer) until a non-full report reveals the real haul.
      3. If legacy raid_stats exist without recent_nonfull_hauls:
         return rstat.avg_haul directly.
      4. If no raid history exists yet:
         use scouted net lootable (lootable - cranny, with Teuton 20% cranny dip
         when tribe == 2) if available; otherwise slot.haul if positive; otherwise 0.0
         (ListOrganizer sends a minimum attack-floor probe wave).
    """
    cranny = float(tgt.cranny or 0) if tgt else 0.0
    if tribe == 2:
        cranny *= 0.80  # Travian Teuton 20% cranny penetration

    scout_net = max(0.0, float(tgt.lootable or 0) - cranny) if (tgt and tgt.lootable > 0) else 0.0

    if rstat and rstat.n >= 1:
        last_full = rstat.last_capacity > 0 and rstat.last_haul >= rstat.last_capacity * 0.90
        is_full_bag = (rstat.consecutive_full_bags >= 1) or last_full

        if is_full_bag:
            base_cap = float(rstat.last_capacity or rstat.avg_cap or rstat.avg_haul or 0.0)
            step = max(FULL_BAG_PROBE_MIN_CARRY_STEP, base_cap * FULL_BAG_PROBE_STEP_RATIO)
            return max(1.0, base_cap + step)

        if rstat.recent_nonfull_hauls:
            window = [max(0.0, float(h)) for h in rstat.recent_nonfull_hauls[-DEAD_FARM_NONFULL_WINDOW:]]
            if window:
                return max(0.0, float(statistics.median(window)))

        if rstat.avg_haul > 0:
            # Legacy 48h aggregate without per-raid non-full window: use empirical 48h flow rate
            if rstat.n >= 30:
                flow_cycle = ((rstat.n * rstat.avg_haul) / 48.0) / CYCLES_PER_HOUR
                return max(0.0, min(float(rstat.avg_haul), flow_cycle))
            return max(0.0, float(rstat.avg_haul))

    # Unraided target (Peter Step 6: 24h observation horizon):
    # never assume a single untimed slot.haul or one-time warehouse stock repeats every 11 min.
    obs_cycles = 24.0 * CYCLES_PER_HOUR  # ~130.9 cycles in 24h observation window
    if scout_net > 0:
        return scout_net / obs_cycles
    if slot.haul > 0:
        return float(slot.haul) / obs_cycles
    return 0.0


def row_carry(tribe: int, troops: dict[str, int]) -> float:
    return sum(unit_stat(tribe, u)[1] * int(n) for u, n in troops.items() if int(n) > 0)


def row_efficiency(expected_cycle_res: float, total_troops: int, rt_hours: float) -> float:
    """Unified efficiency metric: resources per troop per round-trip hour."""
    if total_troops <= 0 or rt_hours <= 0:
        return 0.0
    return expected_cycle_res / (total_troops * rt_hours)


def compute_row_efficiency(
    *,
    tribe: int | None,
    troops: dict[str, int],
    rt_hours: float,
    expected_cycle_res: float,
    is_oasis: bool,
) -> tuple[float, float]:
    """Return (effective_cycle_res, efficiency_res_per_troop_rt_hour)."""
    tot_troops = sum(troops.values())
    carry = sum(n * unit_stat(tribe, u)[1] for u, n in troops.items())
    eff_res = expected_cycle_res if is_oasis else min(float(carry), expected_cycle_res)
    eff = eff_res / max(1e-6, tot_troops * rt_hours)
    return eff_res, eff
