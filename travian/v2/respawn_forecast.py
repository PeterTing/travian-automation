"""Forecast dangerous oasis animals from the latest report and the nerd respawn model."""
from __future__ import annotations

from travian.v2.clearing_plan import EXACT_TIMERS_S
from travian.v2.rules import CYCLE_SECONDS

SPAWN_ORDER = tuple(EXACT_TIMERS_S)


def dangerous_animals(tribe: int | None) -> tuple[str, ...]:
    # Hun 111 tolerates more animals than the Gaul 11 and Teuton rows.
    return ("tiger", "elephant") if int(tribe or 0) == 7 else ("bear", "croc", "tiger", "elephant")


def forecast_strong_respawn(
    *,
    tribe: int | None,
    animals: dict[str, int] | None,
    elapsed_since_clear_s: float,
    raid_one_way_s: float,
    report_age_s: float = 0.0,
) -> bool:
    """Return True when the raid sent this cycle may meet dangerous respawned animals.

    Respawning is random, so this is an estimate, not a certainty.
    """
    from travian.sim.constants import OASIS_RESPAWN_PROFILES

    strong = dangerous_animals(tribe)
    present = {str(k).lower(): int(v or 0) for k, v in (animals or {}).items() if int(v or 0) > 0}
    if "crocodile" in present:
        present["croc"] = present.pop("crocodile")
    if any(present.get(s, 0) > 0 for s in strong):
        return True

    horizon = max(0.0, raid_one_way_s) + CYCLE_SECONDS
    observed = [s for s in SPAWN_ORDER if present.get(s, 0)]
    if observed:
        idx = SPAWN_ORDER.index(observed[-1])
        nxt = next((s for s in SPAWN_ORDER[idx + 1:] if s in strong), None)
        if nxt is not None:
            # A rolled plan may omit intermediate species; use the next dangerous
            # species' own timer from the latest report as the earliest estimate.
            return EXACT_TIMERS_S[nxt] - max(0.0, report_age_s) <= horizon
        return False

    # Empty report: use the shorter calibrated cooldown so either profile is covered.
    cooldown = float(OASIS_RESPAWN_PROFILES["fast"]["cooldown_range_s"][0])  # type: ignore[index]
    prefix = 0.0
    for sp in SPAWN_ORDER[:SPAWN_ORDER.index(strong[0])]:
        hi = 6 if sp in ("rat", "spider", "snake") else 4
        prefix += 0.45 * ((hi + 1) / 2.0) * EXACT_TIMERS_S[sp]
    first = EXACT_TIMERS_S[strong[0]]
    estimate = cooldown + min(prefix, first + prefix * 0.25)
    return elapsed_since_clear_s + horizon >= estimate
