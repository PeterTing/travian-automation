"""TravianSimWorld: stateful offline Travian Legends world with pluggable subsystems."""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any

from travian.sim.competitors import CompetitorAgent
from travian.sim.constants import (
    ANIMAL_KILL_REWARD_PER_RES,
    ANIMAL_SPAWN_ORDER,
    ANIMAL_SPAWN_TIMERS_S,
    OASIS_ANIMAL_POOLS,
    OASIS_ANOMALY_PROB,
    OASIS_ANOMALY_SPECIES,
    OASIS_COOLDOWN_RANGE_S,
    OASIS_MAX_ANIMALS_UNCERTAIN,
    OASIS_RAID_TRIGGER_PROB,
    OASIS_RESPAWN_PROFILES,
    OASIS_RESPAWN_PER_HOUR_UNCERTAIN,
    WAREHOUSE_CAPACITY,
)
from travian.sim.mechanics import (
    compute_raid_loot,
    round_trip_seconds,
    simulate_normal_combat,
    simulate_raid_combat,
    simulate_scout,
    torus_distance,
    total_carry_capacity,
    travel_time_seconds,
)
from travian.sim.subsystems import (
    AllianceSubsystem,
    CelebrationSubsystem,
    ConstructionSubsystem,
    DefenseAlertSubsystem,
    ExpansionSubsystem,
    HeroAdventureSubsystem,
    MarketSubsystem,
    NotificationSubsystem,
    SimSubsystem,
    TasksSubsystem,
    TrainingSubsystem,
)


@dataclass
class SimVillage:
    village_id: int
    name: str
    tribe: int
    x: int
    y: int
    home_troops: dict[str, int] = field(default_factory=dict)
    total_troops: dict[str, int] = field(default_factory=dict)
    tournament_level: int = 0
    artifact_factor: float = 1.0
    smithy: dict[str, int] = field(default_factory=dict)
    resources: dict[str, float] = field(default_factory=lambda: {"wood": 5000.0, "clay": 5000.0, "iron": 5000.0, "crop": 5000.0})
    warehouse_level: int = 20
    disabled: bool = False


@dataclass
class SimOasis:
    x: int
    y: int
    oasis_type: str = "crop"
    animals: dict[str, int] = field(default_factory=dict)
    respawn_per_hour: float = OASIS_RESPAWN_PER_HOUR_UNCERTAIN
    max_animals: int = OASIS_MAX_ANIMALS_UNCERTAIN
    last_cleared_at: float = 0.0
    # Exact "Oasis farming from a nerd" state machine:
    spawn_plan: list[str] = field(default_factory=list)
    spawn_timer_s: float = 0.0
    cooldown_until: float = 0.0

    def roll_spawn_plan(self, rng) -> list[str]:
        pool = OASIS_ANIMAL_POOLS.get(self.oasis_type, ("rat", "spider", "boar"))
        counts: dict[str, int] = {}
        for sp in pool:
            if self.oasis_type in ("crop", "crop50"):
                if rng.random() < 0.45:
                    hi = 6 if sp in ("rat", "spider", "snake") else (4 if sp in ("bear", "croc", "tiger") else 2)
                    counts[sp] = rng.randint(1, hi)
            else:
                hi = 7 if sp in ("rat", "spider") else (5 if sp in ("bat", "boar", "wolf") else 3)
                counts[sp] = rng.randint(1, hi)
        if not counts:
            counts[pool[0]] = rng.randint(2, 5)
        # Occasional anomaly spawn on non-crop oases (empirically 7.5% in VM oasis_cache)
        if self.oasis_type not in ("crop", "crop50") and rng.random() < OASIS_ANOMALY_PROB:
            anom = rng.choice(OASIS_ANOMALY_SPECIES)
            counts[anom] = counts.get(anom, 0) + rng.randint(1, 2)
        plan: list[str] = []
        for sp in ANIMAL_SPAWN_ORDER:
            n = counts.get(sp, 0)
            if n > 0:
                plan.extend([sp] * n)
        self.spawn_plan = plan
        self.spawn_timer_s = 0.0
        return plan

    def advance_spawn(self, dt_s: float, now: float, rng, *, profile: str = "slow") -> int:
        cfg = OASIS_RESPAWN_PROFILES.get(profile, OASIS_RESPAWN_PROFILES["slow"])
        lo, hi = cfg["cooldown_range_s"]  # type: ignore[misc]
        spontaneous = bool(cfg.get("spontaneous_on_expiry", True))
        if not self.spawn_plan:
            if spontaneous and now >= self.cooldown_until and sum(self.animals.values()) < self.max_animals:
                self.roll_spawn_plan(rng)
            else:
                return 0
        spawned = 0
        rem = dt_s
        while rem > 0 and self.spawn_plan:
            nxt = self.spawn_plan[0]
            need = max(0.0, float(ANIMAL_SPAWN_TIMERS_S.get(nxt, 600)) - self.spawn_timer_s)
            if rem >= need:
                rem -= need
                self.spawn_plan.pop(0)
                self.spawn_timer_s = 0.0
                if sum(self.animals.values()) < self.max_animals:
                    self.animals[nxt] = self.animals.get(nxt, 0) + 1
                    spawned += 1
            else:
                self.spawn_timer_s += rem
                rem = 0.0
        if not self.spawn_plan:
            self.cooldown_until = now + rng.uniform(lo, hi)
        return spawned

    def maybe_trigger_respawn(self, now: float, rng, *, profile: str = "slow") -> bool:
        if self.spawn_plan or now < self.cooldown_until:
            return False
        cfg = OASIS_RESPAWN_PROFILES.get(profile, OASIS_RESPAWN_PROFILES["slow"])
        prob = float(cfg.get("raid_trigger_prob", OASIS_RAID_TRIGGER_PROB))  # type: ignore[arg-type]
        if rng.random() < prob:
            self.roll_spawn_plan(rng)
            return True
        return False

    @property
    def xy(self) -> str:
        return f"{self.x}|{self.y}"


@dataclass
class SimDeadFarm:
    village_id: int
    x: int
    y: int
    name: str
    tribe: int = 1
    player_id: int = 9000
    player_name: str = "DeadPlayer"
    alliance_id: int = 0
    alliance_name: str = ""
    population: int = 300
    is_natars: bool = False
    production_per_hour: dict[str, float] = field(
        default_factory=lambda: {"wood": 250.0, "clay": 250.0, "iron": 250.0, "crop": 250.0}
    )
    resources: dict[str, float] = field(
        default_factory=lambda: {"wood": 1500.0, "clay": 1500.0, "iron": 1500.0, "crop": 1500.0}
    )
    warehouse_level: int = 10
    cranny_level: int = 0
    wall_level: int = 0
    residence_level: int = 0
    defenders: dict[str, int] = field(default_factory=dict)

    @property
    def xy(self) -> str:
        return f"{self.x}|{self.y}"


@dataclass
class SimSlot:
    slot_id: int
    list_id: int
    village_id: int
    list_name: str
    x: int
    y: int
    troops: dict[str, int]
    active: bool = True
    is_oasis: bool = False
    target_name: str = ""
    last_sword: str = "green"
    last_haul: int = 0
    last_carry: int = 0

    @property
    def xy(self) -> str:
        return f"{self.x}|{self.y}"


@dataclass
class SimFarmList:
    list_id: int
    village_id: int
    name: str
    only_losses: bool = True
    slots: dict[int, SimSlot] = field(default_factory=dict)


@dataclass
class SimMovement:
    movement_id: int
    kind: str  # "raid" | "clearing" | "scout_res" | "scout_def" | "demolish"
    source_vid: int
    target_xy: str
    troops: dict[str, int]
    sent_at: float
    arrives_at: float
    returns_at: float
    list_id: int = 0
    slot_id: int = 0
    resolved_arrival: bool = False
    returned: bool = False
    survivors: dict[str, int] = field(default_factory=dict)
    loot: dict[str, int] = field(default_factory=dict)


class TravianSimWorld:
    """High-fidelity offline Travian world supporting full v2 & pluggable subsystems."""

    def __init__(self, *, seed: int = 20261231, start_time: float = 1_798_722_000.0, respawn_profile: str = "slow") -> None:
        self.rng = random.Random(seed)
        self.respawn_profile: str = str(respawn_profile or "slow")
        self.now: float = float(start_time)
        self.villages: dict[int, SimVillage] = {}
        self.oases: dict[str, SimOasis] = {}
        self.dead_farms: dict[str, SimDeadFarm] = {}
        self.farm_lists: dict[int, SimFarmList] = {}
        self.movements: list[SimMovement] = []
        self.competitors: list[CompetitorAgent] = []
        self.reports: list[dict[str, Any]] = []

        self._next_list_id = 5000
        self._next_slot_id = 50000
        self._next_move_id = 1

        # Cumulative metrics
        self.total_raid_loot: int = 0
        self.total_oasis_kill_reward: int = 0
        self.total_troops_lost: int = 0
        self.total_raids_sent: int = 0
        self.total_raids_refused: int = 0
        self.total_clearing_sent: int = 0
        self.total_scouts_sent: int = 0
        self.total_demolish_sent: int = 0

        # Pluggable subsystems (current + future extension hooks)
        self.subsystems: dict[str, SimSubsystem] = {}
        for sub in (
            ConstructionSubsystem(),
            TrainingSubsystem(),
            HeroAdventureSubsystem(),
            CelebrationSubsystem(),
            TasksSubsystem(),
            MarketSubsystem(),
            DefenseAlertSubsystem(),
            ExpansionSubsystem(),
            AllianceSubsystem(),
            NotificationSubsystem(),
        ):
            self.register_subsystem(sub)

    def register_subsystem(self, subsystem: SimSubsystem) -> None:
        self.subsystems[subsystem.name] = subsystem

    def add_village(self, v: SimVillage) -> None:
        self.villages[v.village_id] = v

    def add_oasis(self, o: SimOasis) -> None:
        self.oases[o.xy] = o

    def add_dead_farm(self, df: SimDeadFarm) -> None:
        self.dead_farms[df.xy] = df

    def generate_random_dead_farms(
        self,
        count: int,
        *,
        center_x: int,
        center_y: int,
        radius: int = 35,
        start_vid: int = 90000,
    ) -> list[SimDeadFarm]:
        """Generate realistic random dead farms (high/low yield, walls, residences, Natars)."""
        created: list[SimDeadFarm] = []
        for i in range(count):
            for _ in range(30):
                x = max(-200, min(200, center_x + self.rng.randint(-radius, radius)))
                y = max(-200, min(200, center_y + self.rng.randint(-radius, radius)))
                xy = f"{x}|{y}"
                if xy not in self.oases and xy not in self.dead_farms:
                    break
            tier = self.rng.choices(["high", "mid", "low"], weights=[0.2, 0.4, 0.4])[0]
            prod = {"high": 600.0, "mid": 220.0, "low": 60.0}[tier]
            is_natars = self.rng.random() < 0.18
            has_wall = self.rng.random() < 0.25
            has_res = self.rng.random() < 0.15
            df = SimDeadFarm(
                village_id=start_vid + i,
                x=x, y=y,
                name=f"Natars-{i}" if is_natars else f"DeadFarm-{tier}-{i}",
                tribe=self.rng.choice([1, 2, 3, 6, 7]),
                player_id=1 if is_natars else (8000 + i),
                player_name="Natars" if is_natars else f"Player{i}",
                population=self.rng.randint(80, 650),
                is_natars=is_natars,
                production_per_hour={"wood": prod, "clay": prod, "iron": prod, "crop": prod},
                resources={"wood": prod * 4, "clay": prod * 4, "iron": prod * 4, "crop": prod * 4},
                warehouse_level=10,
                cranny_level=self.rng.choice([0, 0, 0, 2, 5]),
                wall_level=self.rng.randint(3, 10) if has_wall else 0,
                residence_level=self.rng.randint(3, 10) if has_res else 0,
            )
            self.add_dead_farm(df)
            created.append(df)
        return created

    def simulate_ceasefire_respawn(self, hours: float = 4.0) -> int:
        """Simulate synchronized oasis respawn during a truce/ceasefire.

        Per 'Oasis farming from a nerd': after truce/update/server start, all oases
        are synchronized—they start respawning together in strict animal order with
        exact per-species timers (5:00..14:00), and enter cooldown together once done.
        """
        spawned_total = 0
        dt_s = max(0.0, float(hours) * 3600.0)
        for o in self.oases.values():
            o.cooldown_until = 0.0
            o.roll_spawn_plan(self.rng)
            spawned_total += o.advance_spawn(dt_s, self.now, self.rng, profile=self.respawn_profile)
        return spawned_total

    def inject_event_conquest(self, xy: str, *, new_player_id: int, new_player_name: str, alliance_name: str = "") -> bool:
        df = self.dead_farms.get(xy)
        if df is None:
            return False
        df.player_id = new_player_id
        df.player_name = new_player_name
        df.alliance_name = alliance_name
        df.is_natars = False
        return True

    def inject_event_sudden_defenders(self, xy: str, defenders: dict[str, int]) -> bool:
        df = self.dead_farms.get(xy)
        if df is None:
            return False
        for u, n in defenders.items():
            df.defenders[u] = df.defenders.get(u, 0) + int(n)
        return True

    def dispatch_movement(
        self,
        *,
        kind: str,
        source_vid: int,
        target_xy: str,
        troops: dict[str, int],
        list_id: int = 0,
        slot_id: int = 0,
    ) -> SimMovement | None:
        v = self.villages.get(source_vid)
        if v is None:
            return None
        clean = {u: int(n) for u, n in troops.items() if int(n) > 0}
        if not clean:
            return None
        # Check home troops affordability
        for u, n in clean.items():
            if v.home_troops.get(u, 0) < n:
                return None
        # Subtract from home_troops
        for u, n in clean.items():
            v.home_troops[u] = v.home_troops.get(u, 0) - n

        tx, ty = map(int, target_xy.split("|"))
        dist = torus_distance(v.x, v.y, tx, ty)
        rt_s = round_trip_seconds(
            dist,
            v.tribe,
            clean,
            tournament_level=v.tournament_level,
            artifact_factor=v.artifact_factor,
        )
        one_way_s = rt_s / 2.0
        mv = SimMovement(
            movement_id=self._next_move_id,
            kind=kind,
            source_vid=source_vid,
            target_xy=target_xy,
            troops=clean,
            sent_at=self.now,
            arrives_at=self.now + one_way_s,
            returns_at=self.now + rt_s,
            list_id=list_id,
            slot_id=slot_id,
            survivors=dict(clean),
        )
        self._next_move_id += 1
        self.movements.append(mv)
        if kind == "clearing":
            self.total_clearing_sent += 1
        elif kind.startswith("scout"):
            self.total_scouts_sent += 1
        elif kind == "demolish":
            self.total_demolish_sent += 1
        return mv

    def advance(self, dt_s: float) -> None:
        """Advance simulated world by dt_s seconds (production, respawn, competitors, movements, subsystems)."""
        if dt_s <= 0:
            return
        dt_h = dt_s / 3600.0
        self.now += dt_s

        # 1. Dead farm resource production up to warehouse cap
        for df in self.dead_farms.values():
            cap = float(WAREHOUSE_CAPACITY[max(0, min(20, df.warehouse_level))])
            for r in ("wood", "clay", "iron", "crop"):
                df.resources[r] = min(cap, df.resources.get(r, 0.0) + df.production_per_hour.get(r, 0.0) * dt_h)

        # 2. Exact sequential oasis animal respawn (spawn plan + fixed timer + cooldown)
        for o in self.oases.values():
            o.advance_spawn(dt_s, self.now, self.rng, profile=self.respawn_profile)

        # 3. Competitor oasis raids (steal animals before our waves arrive)
        for comp in self.competitors:
            if comp.next_raid_at <= 0:
                comp.next_raid_at = self.now + self.rng.uniform(60.0, comp.interval_s)
            while self.now >= comp.next_raid_at:
                comp.next_raid_at += comp.interval_s
                nearby = [
                    o for o in self.oases.values()
                    if sum(o.animals.values()) > 0
                    and torus_distance(comp.village_x, comp.village_y, o.x, o.y) <= comp.radius
                ]
                if nearby:
                    target_o = self.rng.choice(nearby)
                    # Competitor clears up to 2 small animals
                    stolen = 0
                    for a in list(target_o.animals.keys()):
                        take = min(target_o.animals[a], 2 - stolen)
                        if take > 0:
                            target_o.animals[a] -= take
                            if target_o.animals[a] <= 0:
                                del target_o.animals[a]
                            stolen += take
                        if stolen >= 2:
                            break
                    target_o.maybe_trigger_respawn(self.now, self.rng, profile=self.respawn_profile)
                    comp.raids_completed += 1
                    comp.animals_stolen += stolen

        # 4. Resolve arriving & returning movements
        for mv in self.movements:
            if not mv.resolved_arrival and self.now >= mv.arrives_at:
                self._resolve_arrival(mv)
            if not mv.returned and self.now >= mv.returns_at:
                self._resolve_return(mv)
        self.movements = [m for m in self.movements if not m.returned]

        # 5. Tick all pluggable subsystems
        for sub in self.subsystems.values():
            sub.tick(self, dt_s)

    def _resolve_arrival(self, mv: SimMovement) -> None:
        mv.resolved_arrival = True
        v = self.villages.get(mv.source_vid)
        if v is None:
            return
        slot = self._find_slot(mv.list_id, mv.slot_id)

        if mv.kind in ("raid", "clearing"):
            mode = "raid" if mv.kind == "raid" else "normal"
            oasis = self.oases.get(mv.target_xy)
            df = self.dead_farms.get(mv.target_xy)
            if oasis is not None:
                c = (simulate_raid_combat if mode == "raid" else simulate_normal_combat)(
                    attacker_tribe=v.tribe,
                    attacker_troops=mv.troops,
                    animals=oasis.animals,
                    attacker_smithy=v.smithy,
                )
                oasis.animals = dict(c.animal_survivors)
                if not oasis.animals:
                    oasis.last_cleared_at = self.now
                oasis.maybe_trigger_respawn(self.now, self.rng, profile=self.respawn_profile)
                mv.survivors = dict(c.attacker_survivors)
                lost = sum(c.attacker_losses.values())
                self.total_troops_lost += lost
                for u, cnt in c.attacker_losses.items():
                    v.total_troops[u] = max(0, v.total_troops.get(u, 0) - cnt)
                self.total_oasis_kill_reward += c.animal_kill_reward
                if slot is not None:
                    slot.last_sword = c.sword_color
                    slot.last_haul = c.animal_kill_reward
                    slot.last_carry = total_carry_capacity(v.tribe, mv.troops)
                self.reports.append({
                    "at": self.now, "kind": mv.kind, "source_vid": mv.source_vid,
                    "xy": mv.target_xy, "is_oasis": True, "sword": c.sword_color,
                    "losses": c.attacker_losses, "kill_reward": c.animal_kill_reward,
                })
            elif df is not None:
                c = (simulate_raid_combat if mode == "raid" else simulate_normal_combat)(
                    attacker_tribe=v.tribe,
                    attacker_troops=mv.troops,
                    defender_tribe=df.tribe,
                    defender_troops=df.defenders,
                    wall_level=df.wall_level,
                    residence_level=df.residence_level,
                    attacker_smithy=v.smithy,
                )
                df.defenders = dict(c.defender_survivors)
                mv.survivors = dict(c.attacker_survivors)
                lost = sum(c.attacker_losses.values())
                self.total_troops_lost += lost
                for u, cnt in c.attacker_losses.items():
                    v.total_troops[u] = max(0, v.total_troops.get(u, 0) - cnt)
                carry = total_carry_capacity(v.tribe, mv.survivors)
                loot = compute_raid_loot(
                    carry, df.resources,
                    cranny_level=df.cranny_level,
                    defender_tribe=df.tribe,
                    attacker_tribe=v.tribe,
                ) if mv.survivors else {"wood": 0, "clay": 0, "iron": 0, "crop": 0}
                for r, amt in loot.items():
                    df.resources[r] = max(0.0, df.resources.get(r, 0.0) - amt)
                mv.loot = loot
                haul = sum(loot.values())
                self.total_raid_loot += haul
                if slot is not None:
                    slot.last_sword = c.sword_color
                    slot.last_haul = haul
                    slot.last_carry = total_carry_capacity(v.tribe, mv.troops)
                self.reports.append({
                    "at": self.now, "kind": mv.kind, "source_vid": mv.source_vid,
                    "xy": mv.target_xy, "is_oasis": False, "sword": c.sword_color,
                    "losses": c.attacker_losses, "haul": haul, "carry": carry,
                })
        elif mv.kind in ("scout_res", "scout_def"):
            df = self.dead_farms.get(mv.target_xy)
            if df is not None:
                sc = simulate_scout(
                    attacker_tribe=v.tribe,
                    scouts_sent=sum(mv.troops.values()),
                    defender_tribe=df.tribe,
                    defender_troops=df.defenders,
                    resources=df.resources,
                    wall_level=df.wall_level,
                    residence_level=df.residence_level,
                    mode="resources" if mv.kind == "scout_res" else "defenses",
                )
                self.reports.append({
                    "at": self.now, "kind": mv.kind, "source_vid": mv.source_vid,
                    "xy": mv.target_xy, "ok": sc.ok, "has_defenders": sc.has_defenders,
                    "defenders": dict(sc.defenders) if mv.kind == "scout_def" else {},
                    "wall_level": sc.wall_level, "residence_level": sc.residence_level,
                    "resources": sc.resources,
                })
        elif mv.kind == "demolish":
            df = self.dead_farms.get(mv.target_xy)
            if df is not None:
                c = simulate_normal_combat(
                    attacker_tribe=v.tribe,
                    attacker_troops=mv.troops,
                    defender_tribe=df.tribe,
                    defender_troops=df.defenders,
                    wall_level=df.wall_level,
                    residence_level=df.residence_level,
                )
                mv.survivors = dict(c.attacker_survivors)
                if c.attacker_won:
                    if mv.troops.get("t7", 0) > 0:
                        df.wall_level = 0
                    if mv.troops.get("t8", 0) > 0:
                        df.residence_level = 0
                self.reports.append({
                    "at": self.now, "kind": "demolish", "source_vid": mv.source_vid,
                    "xy": mv.target_xy, "ok": c.attacker_won,
                    "wall_after": df.wall_level, "residence_after": df.residence_level,
                })

    def _resolve_return(self, mv: SimMovement) -> None:
        mv.returned = True
        v = self.villages.get(mv.source_vid)
        if v is None:
            return
        for u, n in mv.survivors.items():
            if n > 0:
                v.home_troops[u] = v.home_troops.get(u, 0) + n
        for r, amt in mv.loot.items():
            cap = float(WAREHOUSE_CAPACITY[max(0, min(20, v.warehouse_level))])
            v.resources[r] = min(cap, v.resources.get(r, 0.0) + amt)

    def _find_slot(self, list_id: int, slot_id: int) -> SimSlot | None:
        fl = self.farm_lists.get(list_id)
        if fl is None:
            return None
        return fl.slots.get(slot_id)
