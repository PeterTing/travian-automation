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
    """Estimate sustainable lootable resources per 11-min cycle from raid_stats & scouted intel.

    Balances two requirements:
      1. Never inflate standing warehouse stock into a 11-min regenerating flow
         (e.g. 214k warehouse with n=92 raids/48h -> ~996-1245/cycle, NOT 53k/cycle).
      2. Never collapse sparsely-raided targets (n < 30 due to ceasefire/downtime/long RT)
         or freshly-scouted targets (n == 0) down to 15-25 res/cycle (1 troop).
    """
    if rstat and rstat.n >= 1 and rstat.avg_haul > 0:
        full_bag = (
            (rstat.avg_cap > 0 and rstat.avg_haul >= rstat.avg_cap * 0.92)
            or (rstat.consecutive_full_bags >= 2)
        )
        if rstat.consecutive_full_bags >= 2 and rstat.last_capacity > 0:
            # Active full-bag throttling: scale up from current wave capacity so same_unit
            # climbs to match real production instead of getting trapped by historical small waves.
            upsize = min(4000.0, max(float(rstat.last_capacity), float(rstat.last_haul)) * 1.60)
            return max(30.0, upsize)
        if rstat.n >= 30:
            # Sufficient 48h history: empirical hourly flow converted to 11-min cycle
            empirical_hr = (rstat.n * rstat.avg_haul) / 48.0
            if full_bag:
                empirical_hr *= 1.25
            cycle_est = min(rstat.avg_haul * 1.25, empirical_hr / CYCLES_PER_HOUR)
            return max(30.0, cycle_est)
        # Sparse 48h sample (n < 30, e.g. post-ceasefire / long RT): do NOT divide by 48h!
        # Use observed avg_haul directly (bounded conservatively) with full-bag upsize.
        mult = 1.25 if full_bag else 0.70
        return max(30.0, min(650.0, float(rstat.avg_haul) * mult))

    # No 48h raid_stats: use scouted resources or last haul without collapsing to 25 res
    last_haul = float(slot.haul or 0)
    if last_haul > 0:
        return max(35.0, min(450.0, last_haul * 0.55))
    if tgt and tgt.lootable > 0:
        return max(50.0, min(300.0, float(tgt.lootable) * 0.02))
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
