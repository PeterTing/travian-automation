"""Conservative empirical efficiency calculations for dead farms and oases (§8)."""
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
OASIS_STALE_REPORT_HOURS = 2.0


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
    """Estimate warehouse resource reward per send cycle from animal kills (40/80/120).

    Per §8.4 (competitor-aware dynamic oasis efficiency):
      1. When recent_kill_rewards exist (rolling window K=6), compute EWMA (alpha=0.4).
      2. If last_report_age_hours > 2h, regress EWMA halfway toward the oasis-type base reward.
      3. Competition is not a separate constant. §8.4 says a competitor shows up as lower
         observed kill rewards than the type base, so the EWMA (and, without history, the
         observed-animals / expected-respawn ratio) already carries it. The earlier fixed
         0.75 multiplier was not specified by Peter or §8 and is removed.
      4. When kill-reward history is missing, fall back to observed animals vs expected respawn
         (if last_cleared_hours_ago is known) or type base + bounded animal snapshot.
    """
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

    # Fallback when kill-reward history is missing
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
    """Physics-based lootable resource estimate per 11-min raid cycle.

    Grounded in Travian mechanics instead of ad-hoc multipliers:
      1. Steady production per cycle: village population * 4.0 res/hr (4 resources),
         converted to per-11-min cycle (CYCLES_PER_HOUR ~= 5.45).
      2. Cranny deduction: subtract tgt.cranny (with Teuton 20% cranny penetration when tribe==2).
      3. Standing warehouse stock drain: (tgt.lootable - cranny) drained over a bounded horizon
         ONLY when 48h raid history is absent or sparse (n < 30). Once n >= 30, 48h of raiding
         has already drained standing stock, so steady-state flow dominates and stale scout
         snapshots cannot inflate estimates.
      4. Full-bag detection: when recent raids hit >= 90% carry capacity, size to the physics
         upper bound (production + eligible standing drain, observed max_haul, or last_capacity
         + production increment) instead of an arbitrary last_capacity * 1.6 multiplier.
    """
    cranny = float(tgt.cranny or 0) if tgt else 0.0
    if tribe == 2:
        cranny *= 0.80  # Teuton 20% cranny dip

    pop = int(tgt.pop or 0) if tgt else 0
    prod_hr = min(8000.0, max(240.0, pop * 4.4)) if pop > 0 else 0.0
    prod_cycle = prod_hr / CYCLES_PER_HOUR

    scout_net = max(0.0, float(tgt.lootable or 0) - cranny) if tgt and tgt.lootable > 0 else 0.0

    if rstat and rstat.n >= 1 and rstat.avg_haul > 0:
        avg_full = rstat.avg_cap > 0 and rstat.avg_haul >= rstat.avg_cap * 0.90
        last_full = rstat.last_capacity > 0 and rstat.last_haul >= rstat.last_capacity * 0.90
        if rstat.consecutive_full_bags >= 1 or last_full:
            # Capacity-throttled on recent raid:
            # - Production per cycle + standing warehouse drain (when scouted and not yet drained by dense 48h raiding)
            # - Plus O(log N) doubling probe on last_capacity so throttled rows converge rapidly instead of crawling
            standing_drain = min(3000.0, scout_net / 6.0) if (scout_net > 0 and rstat.n < 180) else 0.0
            probe_cap = float(rstat.last_capacity or rstat.avg_haul) + max(prod_cycle, 180.0)
            physics_target = max(
                prod_cycle + standing_drain,
                float(rstat.max_haul or rstat.avg_haul),
                probe_cap,
            )
            cap_limit = max(2400.0, prod_cycle * 3.0) if rstat.n >= 180 else 6000.0
            return max(30.0, min(cap_limit, physics_target))
        if rstat.n >= 30:
            # Unthrottled with 48h history:
            # Only trust (n * avg_haul)/48h as a steady-state flow when cadence was dense (n >= 180 in 48h);
            # otherwise ceasefire / downtime makes 48h-average artificially low, so floor at prod_cycle
            # (never exceeding observed avg_haul * 1.15).
            empirical_cycle = ((rstat.n * rstat.avg_haul) / 48.0) / CYCLES_PER_HOUR
            if avg_full:
                empirical_cycle *= 1.25
            if rstat.n < 48 and prod_cycle > 0:
                empirical_cycle = max(empirical_cycle, min(rstat.avg_haul, prod_cycle))
            cycle_est = min(rstat.avg_haul * 1.25, empirical_cycle)
            return max(30.0, cycle_est)
        # Sparse unthrottled sample (n < 30): observed avg_haul floored by steady production
        return max(30.0, min(2000.0, max(float(rstat.avg_haul), prod_cycle)))

    # No 48h raid_stats yet: combine steady production + bounded standing warehouse drain
    if scout_net > 0 or prod_cycle > 0:
        standing_drain = min(2400.0, scout_net / 6.0) if scout_net > 0 else 0.0
        return max(50.0, min(3000.0, prod_cycle + standing_drain))
    last_haul = float(slot.haul or 0)
    if last_haul > 0:
        return max(35.0, min(400.0, last_haul))
    return 60.0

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
