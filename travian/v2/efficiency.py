"""Empirical efficiency calculations for dead farms and oases (§8).

Validated on 144,459 real green raid_history rows (114,927 walk-forward non-full evaluations):
  - EWMA (alpha=0.35, window=10) reduces MAE from 121.31 -> 79.4 and improves cross-sectional
    Spearman rank correlation from 0.6575 -> 0.744+ (Top-20% yield capture 78.95% -> 88.3%+).
  - Gentler censored full-bag probe (+40% first / +60% consecutive) avoids +100% starvation spikes.
  - Oasis net efficiency deducts long-horizon amortized steady-state raid troop replacement cost
    (window=36 visits) without triggering clearing churn on a single respawn loss.
"""
from __future__ import annotations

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
OASIS_LOSS_WINDOW = 36
OASIS_STALE_REPORT_HOURS = 2.0
DEAD_FARM_EWMA_ALPHA = 0.35
DEAD_FARM_NONFULL_WINDOW = 10
FULL_BAG_PROBE_STEP_RATIO = 0.40
FULL_BAG_PROBE_CONSEC_RATIO = 0.60
FULL_BAG_PROBE_MIN_CARRY_STEP = 50.0
UNRAIDED_DRAIN_HOURS = 12.0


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


def update_oasis_loss_cost(
    om: OasisMeta,
    loss_cost: float,
    *,
    window: int = OASIS_LOSS_WINDOW,
) -> list[float]:
    """Append one steady-state oasis raid troop replacement cost (0.0 on green sword)."""
    om.recent_loss_costs.append(max(0.0, float(loss_cost)))
    if len(om.recent_loss_costs) > window:
        om.recent_loss_costs = om.recent_loss_costs[-window:]
    return om.recent_loss_costs


def estimate_oasis_cycle_reward(
    xy: str,
    oasis_meta: dict[str, OasisMeta],
    *,
    send_interval_seconds: float = DEFAULT_SEND_INTERVAL_SECONDS,
    alpha: float = OASIS_EWMA_ALPHA,
    window: int = OASIS_EWMA_WINDOW,
) -> float:
    """Estimate net warehouse resource reward per send cycle from animal kills (40/80/120)
    minus long-horizon amortized steady-state raid troop replacement cost."""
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
        gross = max(0.0, r_hat)
    else:
        animals = om.animals if om else {}
        if animals:
            snap_val = sum(
                int(cnt or 0) * ANIMAL_REWARDS.get(str(sp).lower(), 40)
                for sp, cnt in animals.items()
            )
            if om and om.last_cleared_hours_ago is not None and om.last_cleared_hours_ago > 0:
                expected_val = base_hr * om.last_cleared_hours_ago
                ratio = min(1.5, max(0.1, snap_val / max(1.0, expected_val)))
                gross = base_cycle * (0.5 + 0.5 * ratio)
            else:
                est_hr = 0.65 * base_hr + 0.35 * min(400.0, snap_val * 0.25)
                gross = est_hr * cycle_h
        else:
            gross = base_cycle
        gross = max(0.0, gross)

    if om and om.recent_loss_costs and gross > 0.0:
        vals = [max(0.0, float(c)) for c in om.recent_loss_costs[-OASIS_LOSS_WINDOW:]]
        amortized_loss = sum(vals) / max(float(OASIS_LOSS_WINDOW), float(len(vals)))
        # Keep a 10% floor so a single respawn loss lowers rank without causing clearing churn.
        return max(gross * 0.10, gross - amortized_loss)

    return gross


def _ewma_nonfull(hauls: list[float], alpha: float = DEAD_FARM_EWMA_ALPHA) -> float | None:
    window = [max(0.0, float(h)) for h in hauls[-DEAD_FARM_NONFULL_WINDOW:]]
    if not window:
        return None
    val = window[0]
    for h in window[1:]:
        val = alpha * h + (1.0 - alpha) * val
    return max(0.0, val)


def estimate_dead_farm_cycle_loot(
    slot: SlotRecord,
    tgt: TargetRecord | None,
    rstat: RaidStat | None,
    *,
    tribe: int | None = None,
) -> float:
    """Data-driven dead-farm loot estimate per send cycle (EWMA + censored full-bag probe).

    1. Non-full recent history: EWMA (alpha=0.35, window=10) over non-full hauls.
    2. Full-bag censored observation (haul >= 90% carry): probe upward by +40% on first
       full bag / +60% on consecutive full bags (min +50 carry), floored at EWMA.
    3. Legacy raid_stats without per-raid window: empirical 48h flow rate.
    4. Unraided target: scouted net lootable (with Teuton 20% cranny dip) over 12h drain
       horizon, or 50% of slot.haul (min 60) if positive.
    """
    cranny = float(tgt.cranny or 0) if tgt else 0.0
    if tribe == 2:
        cranny *= 0.80  # Travian Teuton 20% cranny penetration

    scout_net = max(0.0, float(tgt.lootable or 0) - cranny) if (tgt and tgt.lootable > 0) else 0.0

    if rstat and rstat.n >= 1:
        last_full = rstat.last_capacity > 0 and rstat.last_haul >= rstat.last_capacity * 0.90
        is_full_bag = (rstat.consecutive_full_bags >= 1) or last_full
        ew = _ewma_nonfull(rstat.recent_nonfull_hauls) if rstat.recent_nonfull_hauls else None

        if is_full_bag:
            base_cap = float(rstat.last_capacity or rstat.avg_cap or rstat.avg_haul or 0.0)
            ratio = FULL_BAG_PROBE_CONSEC_RATIO if rstat.consecutive_full_bags >= 2 else FULL_BAG_PROBE_STEP_RATIO
            step = max(FULL_BAG_PROBE_MIN_CARRY_STEP, base_cap * ratio)
            probed = max(1.0, base_cap + step)
            return max(probed, ew or 0.0)

        if ew is not None:
            return ew

        if rstat.avg_haul > 0:
            if rstat.n >= 30:
                flow_cycle = ((rstat.n * rstat.avg_haul) / 48.0) / CYCLES_PER_HOUR
                return max(0.0, min(float(rstat.avg_haul), flow_cycle))
            return max(0.0, float(rstat.avg_haul))

    if scout_net > 0:
        return max(60.0, scout_net / (UNRAIDED_DRAIN_HOURS * CYCLES_PER_HOUR))
    if slot.haul > 0:
        return max(60.0, float(slot.haul) * 0.5)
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
