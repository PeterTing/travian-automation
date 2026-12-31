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
) -> float:
    """Conservative sustainable loot per 11-min cycle.

    Fixes the v1 sandbox overestimation bugs:
      1. NEVER treat standing warehouse stock (tgt.lootable * 0.25) as an 11-min regenerating flow.
      2. When 48h raid_stats exist (n >= 1), use empirical hourly flow = (n * avg_haul) / 48h,
         converted to per-11-min cycle. Only apply a bounded <=1.25x upside if 48h avg_haul
         consistently hit >=92% of avg_cap (persistent full-bag throttling, not one stale spike).
      3. When no 48h raid_stats exist (n == 0), use a conservative prior from last_haul capped
         at 600 * 0.35 per 11-min cycle (or 40 baseline), avoiding 5.45x extrapolation of one-off hauls.
    """
    if rstat and rstat.n >= 1 and rstat.avg_haul > 0:
        empirical_hr = (rstat.n * rstat.avg_haul) / 48.0
        # If consistently full-bag over >=5 raids in 48h, allow conservative 1.25x upside
        if rstat.n >= 5 and rstat.avg_cap > 0 and rstat.avg_haul >= rstat.avg_cap * 0.92:
            empirical_hr *= 1.25
        # Never exceed a single raid's avg_haul per cycle even if n > 260
        cycle_est = min(rstat.avg_haul * 1.25, empirical_hr / CYCLES_PER_HOUR)
        return max(15.0, cycle_est)

    # No 48h raid history: conservative prior
    last_haul = float(slot.haul or 0)
    if last_haul > 0:
        # Assume last_haul accumulated over ~3 cycles (~33 min) and cap single-sample optimism
        return max(15.0, min(last_haul, 600.0) * 0.35)
    if tgt and tgt.lootable > 0:
        # Unraided scouted stock: conservative 1% per 11-min cycle capped at 180 until 24h observation runs
        return max(15.0, min(180.0, float(tgt.lootable) * 0.01))
    return 25.0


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
