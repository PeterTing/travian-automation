"""Step 6 ObservationTracker: efficiency observation with early graduation for dead farms only.

Peter Decision #1, updated 2027-01-01 12:34:
  - Dead farms only: graduate by default after 6 hours in 觀察效率羊單 and at least
    6 non-full raids. Otherwise remain in observation until 24 hours.
  - Oases NEVER enter observation (after clearing wave, added directly to matching oasis list,
    activated, and sent immediately).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from travian.v2.rules import OBSERVATION_EARLY_HOURS, OBSERVATION_EARLY_MIN_NONFULL, OBSERVATION_HOURS


@dataclass
class ObservationEntry:
    xy: str
    village_id: int
    entered_at: float
    raids_seen: int = 0
    total_haul: float = 0.0
    full_bag_count: int = 0
    nonfull_raids: int = 0
    last_troop_count: int = 2
    classified: bool = False


class ObservationTracker:
    """Persists dead-farm observation windows (up to 24 hours)."""

    def __init__(
        self,
        store_path: str | Path | None = None,
        duration_hours: float = OBSERVATION_HOURS,
        early_graduation_hours: float | None = OBSERVATION_EARLY_HOURS,
        early_graduation_min_nonfull: int = OBSERVATION_EARLY_MIN_NONFULL,
    ) -> None:
        self.store_path = Path(store_path) if store_path else None
        self.duration_seconds = duration_hours * 3600.0
        self.early_graduation_seconds = (
            float(early_graduation_hours) * 3600.0 if early_graduation_hours is not None else None
        )
        self.early_graduation_min_nonfull = int(early_graduation_min_nonfull)
        self.entries: dict[str, ObservationEntry] = {}
        if self.store_path and self.store_path.exists():
            self._load()

    def _load(self) -> None:
        if not self.store_path or not self.store_path.exists():
            return
        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        for xy, d in raw.items():
            self.entries[xy] = ObservationEntry(**d)

    def save(self) -> None:
        if not self.store_path:
            return
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self.store_path.write_text(
            json.dumps({k: asdict(v) for k, v in self.entries.items()}, indent=2),
            encoding="utf-8",
        )

    def admit_dead_farm(
        self,
        *,
        xy: str,
        village_id: int,
        now: float,
        is_oasis: bool = False,
        initial_troops: int = 2,
    ) -> ObservationEntry:
        """Admit a dead farm into 觀察效率羊單. Oases are strictly rejected (Decision #1)."""
        if is_oasis:
            raise ValueError(f"Oasis {xy} must never enter 觀察效率羊單 (Decision #1)")
        if xy not in self.entries or self.entries[xy].classified:
            self.entries[xy] = ObservationEntry(
                xy=xy,
                village_id=village_id,
                entered_at=float(now),
                last_troop_count=max(1, int(initial_troops)),
            )
            self.save()
        return self.entries[xy]

    def record_raid(self, *, xy: str, haul: float, carry_cap: float, troop_count: int) -> int:
        """Record an observed raid and return suggested next troop count (dynamic adjustment)."""
        entry = self.entries[xy]
        entry.raids_seen += 1
        entry.total_haul += max(0.0, float(haul))
        full = carry_cap > 0 and haul >= carry_cap * 0.95
        if full:
            entry.full_bag_count += 1
            suggested = max(troop_count + 2, int(round(troop_count * 1.4)))
        else:
            if carry_cap > 0:
                entry.nonfull_raids += 1
            if carry_cap > 0 and haul < carry_cap * 0.4 and troop_count > 2:
                suggested = max(2, int(round(troop_count * 0.75)))
            else:
                suggested = troop_count
        entry.last_troop_count = suggested
        self.save()
        return suggested

    def is_ready_to_classify(self, xy: str, now: float) -> bool:
        entry = self.entries.get(xy)
        if entry is None or entry.classified:
            return False
        elapsed = float(now) - entry.entered_at
        if elapsed >= self.duration_seconds:
            return True
        if (
            self.early_graduation_seconds is not None
            and elapsed >= self.early_graduation_seconds
            and entry.nonfull_raids >= self.early_graduation_min_nonfull
        ):
            return True
        return False

    def pop_ready_targets(self, now: float) -> list[ObservationEntry]:
        ready: list[ObservationEntry] = []
        for entry in self.entries.values():
            if self.is_ready_to_classify(entry.xy, now):
                entry.classified = True
                ready.append(entry)
        if ready:
            self.save()
        return ready
