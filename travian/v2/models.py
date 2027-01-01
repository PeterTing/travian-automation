"""Typed domain models for travian-automation v2."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


ListKind = Literal[
    "dead",
    "oasis_brick_iron",
    "oasis_other",
    "observation",
    "quarantine_red",
    "quarantine_yellow",
]


@dataclass(frozen=True)
class BandSpec:
    """Efficiency band (Resources / Troop / Round-Trip Hour)."""
    name: str
    min_eff: float
    max_eff: float | None = None  # None = +inf

    def matches(self, eff: float) -> bool:
        if eff < self.min_eff:
            return False
        if self.max_eff is not None and eff >= self.max_eff:
            return False
        return True


@dataclass
class VillageState:
    village_id: int
    name: str
    tribe: int
    x: int
    y: int
    total_troops: dict[str, int] = field(default_factory=dict)
    home_troops: dict[str, int] = field(default_factory=dict)  # observational only; not a budget
    artifact_factor: float = 1.0
    tournament_level: int | None = None
    world_speed: float = 1.0
    clearing_inflight: dict[str, int] = field(default_factory=dict)
    clearing_planned: dict[str, dict[str, int]] = field(default_factory=dict)
    budget_uncertainties: list[str] = field(default_factory=list)
    # Number of queued clearing waves expected to leave in one send cycle. None = reserve all.
    clearing_planned_limit: int | None = None
    # Oases already covered by an in-flight clearing wave -> troops of that wave.
    clearing_covered: dict[str, dict[str, int]] = field(default_factory=dict)

    def reserved_planned_clearing(self) -> dict[str, dict[str, int]]:
        items = list(self.clearing_planned.items())
        if self.clearing_planned_limit is not None:
            items = items[: max(0, int(self.clearing_planned_limit))]
        return dict(items)

    def clearing_reserve(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for u, n in self.clearing_inflight.items():
            out[u] = out.get(u, 0) + max(0, int(n or 0))
        for troops in self.reserved_planned_clearing().values():
            for u, n in troops.items():
                out[u] = out.get(u, 0) + max(0, int(n or 0))
        return out

    def steady_budget(self) -> dict[str, int]:
        """Peter 16:10: total troops minus clearing reserve. Troops keep returning."""
        reserve = self.clearing_reserve()
        return {
            u: max(0, int(n or 0) - reserve.get(u, 0))
            for u, n in self.total_troops.items()
            if int(n or 0) > 0
        }


@dataclass
class TargetRecord:
    xy: str
    x: int
    y: int
    village_id: int | None = None
    player_id: int | None = None
    is_natars: bool = False
    alliance_id: int | None = None
    alliance_name: str = ""
    pop: int = 0
    state: str = ""
    fail_reason: str = ""
    wall: int | None = None
    res: int | None = None
    pal: int | None = None
    has_def: int | None = None
    lootable: int = 0
    cranny: int = 0
    max_res: int = 0


@dataclass
class OasisMeta:
    xy: str
    oasis_type: str = ""
    animals: dict[str, int] = field(default_factory=dict)
    # True only when a clearing wave was verifiably sent AFTER this oasis row was last closed
    # and has landed. animals == {} is NOT evidence of a verified clearing.
    clearing_verified: bool = False
    clearing_note: str = ""
    # §8.4 dynamic competitor-aware oasis efficiency history (optional; falls back when empty)
    recent_kill_rewards: list[float] = field(default_factory=list)
    recent_loss_costs: list[float] = field(default_factory=list)
    last_report_age_hours: float | None = None
    competitor_detected: bool = False
    last_cleared_hours_ago: float | None = None
    observed_age_hours: float | None = None
    last_clear_cycle: int | None = None


@dataclass
class RaidStat:
    xy: str
    n: int = 0
    avg_haul: float = 0.0
    max_haul: float = 0.0
    avg_cap: float = 0.0
    consecutive_full_bags: int = 0
    last_sent_troops: dict[str, int] = field(default_factory=dict)
    last_capacity: float = 0.0
    last_haul: float = 0.0
    recent_nonfull_hauls: list[float] = field(default_factory=list)


@dataclass
class SlotRecord:
    village_id: int
    list_id: int
    list_name: str
    slot_id: Any
    x: int
    y: int
    xy: str
    target_name: str = ""
    distance: float = 10.0
    troops: dict[str, int] = field(default_factory=dict)
    haul: int = 0
    booty_max: int = 0
    icon: int | None = None  # 1=green, 2=yellow, 3=red
    active: bool = False
    is_oasis: bool = False  # explicit target metadata from the game, independent of list name


@dataclass
class PlannedRow:
    village_id: int
    xy: str
    x: int
    y: int
    dx: int
    dy: int
    distance: float
    is_oasis: bool
    oasis_kind: Literal["brick_iron", "other"] | None
    is_natars: bool
    player_id: int | None
    troops: dict[str, int]
    orig_troops: dict[str, int]
    rt_hours: float
    waves: int
    expected_cycle_res: float
    effective_cycle_res: float
    efficiency: float
    active: bool
    icon: int | None = None
    source_list_id: int | None = None
    source_list_name: str = ""
    source_slot_id: Any = None
    source_was_active: bool = False
    band_name: str = ""
    full_bag: bool = False
    consecutive_full_bags: int = 0
    clearing_verified: bool = False
    clearing_in_flight: bool = False
    needs_clearing: bool = False
    preempt_clear: bool = False


@dataclass
class PlannedList:
    name: str
    kind: ListKind
    active: bool
    rows: list[PlannedRow] = field(default_factory=list)
    band_name: str = ""
    close_reason: str = ""
    send_interval_seconds: float = 613.0

    @property
    def avg_efficiency(self) -> float:
        if not self.rows:
            return 0.0
        return sum(r.efficiency for r in self.rows) / len(self.rows)

    @property
    def est_res_per_hour(self) -> float:
        if not self.active:
            return 0.0
        return sum(r.effective_cycle_res for r in self.rows) * (3600.0 / self.send_interval_seconds)


@dataclass
class DiffOp:
    op: Literal["deactivate", "activate", "edit_troops", "move_slot", "quarantine_move", "send_clearing"]
    village_id: int
    xy: str
    target_list: str
    source_list: str = ""
    source_list_id: int | None = None
    source_slot_id: Any = None
    troops: dict[str, int] | None = None
    reason: str = ""


@dataclass
class VillagePlan:
    village_id: int
    village_name: str
    tribe: int
    lists: list[PlannedList] = field(default_factory=list)
    quarantine_red: list[PlannedRow] = field(default_factory=list)
    quarantine_yellow: list[PlannedRow] = field(default_factory=list)
    revived_player_ids: set[int] = field(default_factory=set)
    troops_used_steady: int = 0
    troops_owned_raid: int = 0
    est_dead_res_hr: float = 0.0
    est_oasis_res_hr: float = 0.0
    diffs: list[DiffOp] = field(default_factory=list)
    clearing_reserve: dict[str, int] = field(default_factory=dict)
    budget: dict[str, int] = field(default_factory=dict)
    committed: dict[str, int] = field(default_factory=dict)
    send_interval_seconds: float = 613.0
    budget_uncertainties: list[str] = field(default_factory=list)
    planned_clearing: list[Any] = field(default_factory=list)
    excluded_settler_rows: list[dict[str, Any]] = field(default_factory=list)

    @property
    def est_total_res_hr(self) -> float:
        return self.est_dead_res_hr + self.est_oasis_res_hr

    @property
    def troop_util_pct(self) -> float:
        return round(100.0 * self.troops_used_steady / max(1, self.troops_owned_raid), 1)


@dataclass
class OrganizePlan:
    mode: str
    villages: dict[int, VillagePlan] = field(default_factory=dict)
    cross_village_revived_players: set[int] = field(default_factory=set)
    cross_village_revived_xys: dict[int, list[str]] = field(default_factory=dict)
    # Separate from per-cycle diffs: executed only by the one-time cutover.
    oasis_normalizations: list[Any] = field(default_factory=list)
    disabled_oasis_report: dict[str, Any] = field(default_factory=dict)
    excluded_settler_rows: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_res_hr(self) -> float:
        return sum(v.est_total_res_hr for v in self.villages.values())

    @property
    def dead_res_hr(self) -> float:
        return sum(v.est_dead_res_hr for v in self.villages.values())

    @property
    def oasis_res_hr(self) -> float:
        return sum(v.est_oasis_res_hr for v in self.villages.values())

    @property
    def troop_util_pct(self) -> float:
        used = sum(v.troops_used_steady for v in self.villages.values())
        owned = sum(v.troops_owned_raid for v in self.villages.values())
        return round(100.0 * used / max(1, owned), 1)
